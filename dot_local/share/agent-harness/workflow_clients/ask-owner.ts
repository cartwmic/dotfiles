// The one way a T3 workflow asks the owner, and the one writer of workflows.jsonl. Personal profile only, like the workflows that import it.
//
// Every workflow ask, run-end and stop reaches the Coordinator thread FIRST: `askOwner` sends a short notice to the Coordinator's thread (`t3 thread send <id> -`, the message on stdin),
// then opens the ask card, then logs the answer. Native T3 asks do not reach the Coordinator thread by themselves, so without this the owner is the only one who ever sees a card.
// A failed or skipped notice never changes a run's outcome and never blocks an ask: it is logged (`notify-failed`, `notify-skipped`) and the card says NOT NOTIFIED.
//
// The log rows keep the schema every reader depends on: `utc`, `workflow`, `run`, `stage`, `outcome` (stewards.ts rowTime and the failure scan, test_vouch_workflow.py). The wrapper's own
// rows use stage "ask-owner" and the outcomes ask-notified, ask-answered, notify-skipped, notify-failed and run-end-notified.
//
// Written so tests/t3-workflows/ts_loader.js can load it: every export is `export function`, an async export returns a promise from a plain function, and this file imports no other
// harness file. The things it needs from the workflow (T3, Effect, Schema and an async command runner such as intent-check.ts `runCommand`) are passed to `makeAskOwner`.
// Replay: every effect with a side effect runs inside a journaled step named after the ask, so a replay never sends a second notice or writes a second row.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

export interface OwnerRunner {
  (bin: string, args: string[], opts: { timeout: number; input?: string }): Promise<{ code: number | null; stdout: string; stderr: string }>;
}
export interface OwnerCtx {
  /** The run's name, written on every row. */
  run: string;
  /** The Coordinator thread to notify; "" when none could be found. */
  threadId: string;
  /** Where the id came from: payload, env, file or none. */
  threadSource: string;
}

function stateDir(): string {
  return path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops");
}

/** The path of workflows.jsonl, read from the environment each time so a test can point it elsewhere. */
export function workflowLogPath(): string {
  return path.join(stateDir(), "workflows.jsonl");
}

/** The one writer of workflows.jsonl: `{ utc, ...row }`, one JSON object per line. The row names its own workflow, run, stage (or action) and outcome. */
export function appendWorkflowRow(row: Record<string, unknown>): void {
  const file = workflowLogPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.appendFileSync(file, JSON.stringify({ utc: new Date().toISOString(), ...row }) + "\n", "utf8");
}

/** The Coordinator thread id: the payload's `notifyThreadId`, else env AGENT_COORDINATOR_THREAD_ID, else the file `agent-ops/coordinator-thread-id`. Empty when none is set. */
export function readThreadId(payloadThreadId?: string): { threadId: string; source: string } {
  const ok = (v: unknown) => typeof v === "string" && /^[A-Za-z0-9._:-]{1,200}$/.test(v.trim());
  const fromPayload = String(payloadThreadId ?? "").trim();
  if (ok(fromPayload)) return { threadId: fromPayload, source: "payload" };
  const fromEnv = String(process.env.AGENT_COORDINATOR_THREAD_ID ?? "").trim();
  if (ok(fromEnv)) return { threadId: fromEnv, source: "env" };
  try {
    const fromFile = fs.readFileSync(path.join(stateDir(), "coordinator-thread-id"), "utf8").trim();
    if (ok(fromFile)) return { threadId: fromFile, source: "file" };
  } catch {
    // no file
  }
  return { threadId: "", source: "none" };
}

/** The `t3` binary: ASK_OWNER_T3_BIN (a test's stand-in), then T3CODE_CLI_PATH, then the personal install. */
export function t3Bin(): string {
  return process.env.ASK_OWNER_T3_BIN || process.env.T3CODE_CLI_PATH || path.join(os.homedir(), ".local/bin/t3");
}

const THREAD_ID_SHAPE = /^[A-Za-z0-9._:-]{1,200}$/;

/** One send attempt: `t3 thread send <id> -`, message on stdin. `detail` is the first stderr line (cut to `max`) when it failed. */
async function sendOnce(run: OwnerRunner, threadId: string, message: string, max: number): Promise<{ ok: boolean; detail: string; firstLine: string }> {
  const res = await run(t3Bin(), ["thread", "send", threadId, "-"], { timeout: 30_000, input: message });
  if (res.code === null) return { ok: false, detail: "could not run t3 (missing binary or timeout)", firstLine: "" };
  if (res.code !== 0) {
    const firstLine = String(res.stderr).trim().split("\n")[0] ?? "";
    return { ok: false, detail: `t3 exit ${res.code}: ${firstLine.slice(0, max)}`, firstLine };
  }
  return { ok: true, detail: "", firstLine: "" };
}

/** The id t3 suggests in its error (`Did you mean \`mcp:<id>\`?`), or "" when there is none, it equals `threadId`, or it does not look like a thread id. */
function suggestedThreadId(firstLine: string, threadId: string): string {
  const m = /Did you mean `([^`]+)`\?/.exec(firstLine);
  const suggestion = m ? m[1].trim() : "";
  return THREAD_ID_SHAPE.test(suggestion) && suggestion !== threadId ? suggestion : "";
}

/**
 * Sends `message` to `threadId` (`t3 thread send <id> -`, message on stdin). Never throws or rejects.
 * A bare id can be a real thread, so the id is tried as given first. If t3 fails and its first stderr line suggests another id (`Did you mean \`mcp:<id>\`?`), the send is retried ONCE with that id.
 * `threadIdUsed` and `retriedFrom` are set only when a retry was made; a failed retry keeps both failures in `detail` (bounded to about 300 characters).
 */
export function sendToThread(
  run: OwnerRunner,
  threadId: string,
  message: string,
): Promise<{ ok: boolean; detail: string; threadIdUsed?: string; retriedFrom?: string }> {
  return (async () => {
    try {
      const first = await sendOnce(run, threadId, message, 160);
      if (first.ok) return { ok: true, detail: "" };
      const suggestion = suggestedThreadId(first.firstLine, threadId);
      if (!suggestion) return { ok: false, detail: first.detail.slice(0, 300) };
      const retried = { threadIdUsed: suggestion, retriedFrom: threadId };
      try {
        const second = await sendOnce(run, suggestion, message, 100);
        if (second.ok) return { ok: true, detail: "", ...retried };
        return { ok: false, detail: `${first.detail}; retry with ${suggestion} failed: ${second.detail}`.slice(0, 300), ...retried };
      } catch (err) {
        return { ok: false, detail: `${first.detail}; retry with ${suggestion} failed: ${String((err as Error)?.message ?? err)}`.slice(0, 300), ...retried };
      }
    } catch (err) {
      return { ok: false, detail: String((err as Error)?.message ?? err).slice(0, 160) };
    }
  })();
}

/** The row fields that show a retried send: the id actually used and the id asked for. Empty when no retry was made. */
function retryFields(res: { threadIdUsed?: string; retriedFrom?: string }): Record<string, unknown> {
  return res.threadIdUsed ? { threadIdUsed: res.threadIdUsed, retriedFrom: res.retriedFrom } : {};
}

/**
 * The run-end notice, as a plain promise with no T3 step in it: the body of `notifyRunEnd`'s journaled step, and the one a workflow's `onEnd` calls directly (T3 runs `onEnd` as its own reserved step,
 * outside the run's context, so `T3.step` cannot be called there). Writes the same rows either way (`run-end-notified`, `notify-failed`, `notify-skipped`, with `runOutcome`). Never throws or rejects.
 */
export function sendRunEndNotice(run: OwnerRunner, workflow: string, ctx: OwnerCtx, result: { outcome: string; summary?: string; branch?: string; worktreePath?: string }): Promise<{ ok: boolean }> {
  return (async () => {
    const row = (outcome: string, extra: Record<string, unknown>) => {
      try {
        appendWorkflowRow({ workflow, run: ctx.run, stage: "ask-owner", outcome, ...extra });
      } catch {
        // a log that cannot be written never changes the notice
      }
    };
    if (!ctx.threadId) {
      row("notify-skipped", { detail: "no Coordinator thread id", runOutcome: result.outcome });
      return { ok: false };
    }
    const res = await sendToThread(run, ctx.threadId, runEndNoticeText(workflow, ctx.run, result));
    if (res.ok) row("run-end-notified", { runOutcome: result.outcome, threadId: ctx.threadId, threadIdSource: ctx.threadSource, ...retryFields(res) });
    else row("notify-failed", { detail: res.detail, runOutcome: result.outcome, ...retryFields(res) });
    return { ok: res.ok };
  })();
}

function choicesText(choices: unknown): string {
  if (!Array.isArray(choices) || choices.length === 0) return "";
  return choices.map((c: any) => `${c?.value}${c?.description ? ` — ${String(c.description).slice(0, 160)}` : ""}`).join("; ");
}

/** The text of an ask notice: what is asked, the links, which workflow run it belongs to and the choices. */
export function askNoticeText(workflow: string, run: string, name: string, opts: { title?: string; links?: Array<{ label: string; url: string }>; choices?: unknown }): string {
  const links = Array.isArray(opts.links) ? opts.links.map((l) => `${l.label}: ${l.url}`) : [];
  return [
    `[${workflow} · ${run}] is waiting on the owner (ask "${name}").`,
    String(opts.title ?? "").slice(0, 1500),
    ...links.map((l) => `Link — ${l}`),
    `Choices: ${choicesText(opts.choices) || "(none)"}`,
    "The ask card is open in T3. This notice is for the Coordinator; no reply is needed.",
  ]
    .filter(Boolean)
    .join("\n");
}

/** The text of a run-end notice. */
export function runEndNoticeText(workflow: string, run: string, r: { outcome: string; summary?: string; branch?: string; worktreePath?: string }): string {
  return [
    `[${workflow} · ${run}] ended: ${r.outcome}.`,
    ...(r.branch ? [`Branch: ${r.branch}`] : []),
    ...(r.worktreePath ? [`Worktree: ${r.worktreePath}`] : []),
    ...(r.summary ? [`Summary: ${String(r.summary).slice(0, 600)}`] : []),
  ].join("\n");
}

/**
 * Builds the workflow's owner-facing helpers. `T3` is the whole T3 object (`T3.ask` is read here and nowhere else), `deps` holds Effect, Schema and an async command runner.
 *   resolveThread(payloadId)         journaled step "resolve-thread" -> { ok, threadId, source }
 *   askOwner(name, opts, ctx)        notice -> T3.ask -> answer row; returns what T3.ask returns (an Option). `name` is unique per call site: every inner step name derives from it
 *   notifyRunEnd(ctx, result)        journaled step "notify-run-end": one notice that the run ended
 *   noteRow(ctx, outcome, extra)     one wrapper-stage row for the run
 */
export function makeAskOwner(T3: any, deps: { Effect: any; Schema: any; runCommand: OwnerRunner }, cfg: { workflow: string }) {
  const { Effect, Schema, runCommand } = deps;
  const { step } = T3;
  const row = (ctx: { run: string }, outcome: string, extra: Record<string, unknown> = {}) =>
    appendWorkflowRow({ workflow: cfg.workflow, run: ctx.run, stage: "ask-owner", outcome, ...extra });

  const resolveThread = (payloadThreadId?: string) =>
    step(
      "resolve-thread",
      { returns: Schema.Struct({ ok: Schema.Boolean, threadId: Schema.String, source: Schema.String }) },
      Effect.gen(function* () {
        const r = readThreadId(payloadThreadId);
        return { ok: r.threadId !== "", threadId: r.threadId, source: r.source };
      }),
    );

  const askOwner = (name: string, opts: { title: string; links?: Array<{ label: string; url: string }>; choices?: unknown; timeout?: string }, ctx: OwnerCtx) =>
    Effect.gen(function* () {
      const notice = yield* step(
        `notify-${name}`,
        { returns: Schema.Struct({ notified: Schema.Boolean, startedAtMs: Schema.Number, reason: Schema.String }) },
        Effect.gen(function* () {
          const startedAtMs = Date.now();
          let notified = false;
          let reason = "";
          let retried: Record<string, unknown> = {};
          if (!ctx.threadId) {
            reason = "no Coordinator thread id";
            row(ctx, "notify-skipped", { ask: name, detail: reason });
          } else {
            const res = yield* Effect.promise(() => sendToThread(runCommand, ctx.threadId, askNoticeText(cfg.workflow, ctx.run, name, opts)));
            notified = res.ok;
            retried = retryFields(res);
            if (!res.ok) {
              reason = `the notice to the Coordinator thread failed (${res.detail})`;
              row(ctx, "notify-failed", { ask: name, detail: res.detail, ...retried });
            }
          }
          row(ctx, "ask-notified", { ask: name, notified, threadId: ctx.threadId, threadIdSource: ctx.threadSource, ...retried });
          return { notified, startedAtMs, reason };
        }),
      );
      const asked = notice.notified ? opts : { ...opts, title: `NOT NOTIFIED: ${notice.reason}\n${opts.title}` };
      const answer = yield* T3.ask(name, asked);
      yield* step(
        `log-ask-${name}`,
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          const given = answer && answer._tag === "Some" ? String(answer.value?.choice ?? "") : "timeout";
          row(ctx, "ask-answered", { ask: name, choice: given, waitMs: Math.max(0, Date.now() - notice.startedAtMs) });
          return { ok: true };
        }),
      );
      return answer;
    });

  const notifyRunEnd = (ctx: OwnerCtx, result: { outcome: string; summary?: string; branch?: string; worktreePath?: string }) =>
    step(
      "notify-run-end",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        return yield* Effect.promise(() => sendRunEndNotice(runCommand, cfg.workflow, ctx, result));
      }),
    );

  const noteRow = (ctx: { run: string }, outcome: string, extra: Record<string, unknown> = {}) => row(ctx, outcome, extra);

  return { resolveThread, askOwner, notifyRunEnd, noteRow };
}
