// The Coordinator's scheduled context clear (S5 of the reliability design, D7; Michael approved it on ask 1515 every 12 hours, not daily).
//
// Every 12 hours (03:00 and 15:00 Pacific) it: (1) asks the pinned Coordinator thread to rewrite its hand-over note STATE.md (at most 60 lines); (2) checks the note was written, is not empty,
// is at most 60 lines, and that no other turn started after it; (3) sends a fresh-context turn to the same thread (`t3_thread_send` with `freshContext: true`, from a Haiku builder helper,
// because the `t3` command line has no such flag); (4) checks in code that the fresh turn landed AND that T3 recorded it as fresh (`freshContext = 1` in the run's payload); then logs one row.
// Any failed check logs `coordinator-clear-skipped` with the reason and stops. Nothing clears without a fresh note.
//
// Mechanism is in code: the approval, the env switch, the model, the waits, the checks, the verification and the logging. The helper only sends the one message.
// Every row carries `run` and `duration_ms`. The update turn's timeout comes from observed Coordinator turns (tests/t3-workflows/test_coordinator_clear.py quotes the numbers).
//
// Way back: `STEWARD_COORDINATOR_CLEAR=0` in ~/.config/agent-harness/watchdog.env (read at every run), or `enabled: false` in schedule-approvals.yaml, or `t3 workflow cancel <run id>`.
// A scratch run (payload `allowScratchWhenDisabled: true` with a thread and a state file that are not the real ones) still runs while the switch is off; the real Coordinator never can.
//
// Written so tests/t3-workflows/ts_loader.js can load it: every helper the tests call is `export function`, and the imports are the workflow_clients and seats helpers it needs.
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, readThreadId, t3Bin, workflowLogPath } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { approvalSkipDetail, isEnvSwitchOff, scheduleApprovalNow, stewardHostname } from "../../.local/share/agent-harness/workflow_clients/schedule-approval.ts";

const { workflow, step, agent, daily } = T3;

const NAME = "coordinator-clear";
const MAX_STATE_LINES = 60;
// The update turn. Observed turns on the pinned Coordinator thread (mcp:73124055), read 9 Dec 2026 from statev2.sqlite orchestration_v2_projection_runs (completed_at minus requested_at, 1,508 completed runs): p50 16 s, p90 53 s, p99 153 s, max 766 s, none over 900 s.
// 15 minutes covers the slowest turn seen, so a normal turn never times out into a skip.
const UPDATE_TIMEOUT = "15 minutes";
const SEND_TIMEOUT = "5 minutes";
// The idle wait is a bounded retry: MAX_IDLE_CHECKS reads, IDLE_RETRY_MS apart (about 15 minutes in all). Tests set the env to 0.
const MAX_IDLE_CHECKS = 4;
const VERIFY_POLLS = 6;
const CONSECUTIVE_SKIP_LIMIT = 2;
const READ_MESSAGES = 20;
const BUSY_STATUSES = ["queued", "preparing", "starting", "running", "waiting"];
const SCRATCH_PROJECT = path.join(os.homedir(), ".t3/scratch");

function envMs(name: string, dflt: number): number {
  const raw = (process.env[name] ?? "").trim();
  const n = Number(raw);
  return raw !== "" && Number.isFinite(n) && n >= 0 ? n : dflt;
}
const IDLE_RETRY_MS = envMs("COORDINATOR_CLEAR_RETRY_MS", 5 * 60_000);
const VERIFY_POLL_MS = envMs("COORDINATOR_CLEAR_VERIFY_POLL_MS", 5_000);

// ---- where the note is, and the scratch bypass ----

// The real hand-over note. COORDINATOR_STATE_FILE replaces it (the tests).
export function defaultStatePath(): string {
  return process.env.COORDINATOR_STATE_FILE || path.join(os.homedir(), ".local/share/coordinator-workspace/STATE.md");
}

export function resolveStatePath(payloadStatePath?: string): string {
  const p = String(payloadStatePath ?? "").trim();
  return p !== "" ? p : defaultStatePath();
}

// The path with symlinks resolved. A path that does not exist yet is resolved through its nearest existing parent, so /Users/... and /home/... for the same folder compare equal.
export function canonicalPath(p: string): string {
  const abs = path.resolve(p);
  let existing = abs;
  const rest: string[] = [];
  while (!fs.existsSync(existing) && path.dirname(existing) !== existing) {
    rest.unshift(path.basename(existing));
    existing = path.dirname(existing);
  }
  let real = existing;
  try {
    real = fs.realpathSync(existing);
  } catch {
    // keep the path as written
  }
  return path.join(real, ...rest);
}

const bareId = (id: string): string => id.trim().replace(/^mcp:/, "");

// A scratch run may bypass the switch only when it names a thread and a state file that are NOT the real Coordinator's. It fails closed when the real thread id is unknown.
export function isScratchBypassAllowed(payload: { threadId?: string; statePath?: string; allowScratchWhenDisabled?: boolean } | undefined, realThreadId: string, realStatePath: string): boolean {
  if (!payload || payload.allowScratchWhenDisabled !== true) return false;
  const real = bareId(realThreadId);
  if (real === "") return false;
  const threadId = bareId(String(payload.threadId ?? ""));
  if (threadId === "" || threadId === real) return false;
  const statePath = String(payload.statePath ?? "").trim();
  if (statePath === "") return false;
  return canonicalPath(statePath) !== canonicalPath(realStatePath);
}

// ---- the note ----

export function countLines(text: string): number {
  if (text.trim() === "") return 0;
  return text.replace(/\r?\n$/, "").split(/\r?\n/).length;
}

export type StateCheck = { ok: true; lines: number } | { ok: false; reason: "missing" | "stale" | "empty" | "too-long"; lines: number };

// The note must exist, be newer than before the update turn, be non-empty and be at most maxLines lines. Checked in that order.
export function checkStateFile(filePath: string, beforeMtimeMs: number, maxLines: number = MAX_STATE_LINES): StateCheck {
  let mtimeMs: number;
  try {
    mtimeMs = fs.statSync(filePath).mtimeMs;
  } catch {
    return { ok: false, reason: "missing", lines: 0 };
  }
  const lines = countLines(fs.readFileSync(filePath, "utf8"));
  if (mtimeMs <= beforeMtimeMs) return { ok: false, reason: "stale", lines };
  if (lines === 0) return { ok: false, reason: "empty", lines };
  if (lines > maxLines) return { ok: false, reason: "too-long", lines };
  return { ok: true, lines };
}

export function mtimeOf(filePath: string): number {
  try {
    return fs.statSync(filePath).mtimeMs;
  } catch {
    return 0;
  }
}

// The public Main thread id, matching MAIN_THREAD_ID in decision.ts and watchdog-scan.ts.
const MAIN_THREAD_ID = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf";
const escapeRegExp = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

type Fyi = { id: string; text: string };
type MainReply = { createdAt: string; text: string };
type FyiCheck = { brief: string; status: "ok" | "no-fyis" | "state-changed" | "read-failed"; delivered: string[]; keep: string[]; detail: string };
const normalize = (text: string) => text.trim().replace(/\s+/g, " ");

// Match coordinator-digest's bullet boundaries and whitespace before hashing.
export function parseUnsentFyis(note: string): Fyi[] {
  const bullets: string[] = [];
  let inside = false;
  for (const line of note.split(/\r?\n/)) {
    if (!inside) {
      inside = /^##\s+Unsent\s+FYIs\s*$/i.test(line);
      continue;
    }
    if (/^##\s/.test(line)) break;
    const bullet = /^\s*[-*+]\s+(.*)$/.exec(line);
    if (bullet) bullets.push(bullet[1]);
    else if (bullets.length) bullets[bullets.length - 1] += " " + line;
  }
  return bullets.map(normalize)
    .filter(text => text && !/^(none|nothing|n\/a)\.*$/i.test(text))
    .map(text => ({ id: createHash("sha256").update(text).digest("hex").slice(0, 8), text }));
}

export function deliveredFyiIds(fyis: Fyi[], mainReplies: MainReply[], stateMtimeIso: string): string[] {
  const since = Date.parse(stateMtimeIso);
  const replies = mainReplies.filter(r => Date.parse(r.createdAt) > since).map(r => normalize(r.text));
  return fyis.filter(({ id, text }) => {
    const idToken = new RegExp(`\\b${id}\\b`);
    const textToken = new RegExp(`(?:^|[\\s(\\[:"'])${escapeRegExp(text)}(?:$|[\\s)\\],;:.!?](?:\\s|$))`);
    return replies.some(reply => idToken.test(reply) || textToken.test(reply));
  }).map(fyi => fyi.id);
}

export function mainThreadId(): string {
  return MAIN_THREAD_ID;
}

async function readMainReplies(since: string): Promise<MainReply[]> {
  const id = mainThreadId();
  const sql = `SELECT created_at AS createdAt, json_extract(payload_json, '$.text') AS text
    FROM orchestration_v2_projection_messages
    WHERE thread_id = '${id}' AND role = 'assistant' AND streaming = 0
      AND json_type(payload_json, '$.text') = 'text'
      AND julianday(created_at) > julianday('${since}');`;
  const result = await readProjection(sql, ["-json"]);
  if (result.code !== 0) throw new Error(`sqlite3 exited ${result.code ?? "null"}`);
  return result.stdout.trim() ? JSON.parse(result.stdout) : [];
}

async function prepareUpdateBrief(statePath: string, runKey: string, beforeMtimeMs: number): Promise<FyiCheck> {
  let fyis: Fyi[] = [];
  let delivered: string[] = [];
  let status: FyiCheck["status"] = "no-fyis";
  let detail = "";
  try {
    fyis = parseUnsentFyis(fs.readFileSync(statePath, "utf8"));
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "ENOENT") {
      status = "read-failed";
      detail = `state-read: ${String((err as Error).message ?? err).split("\n")[0]}`;
    }
  }
  if (status !== "read-failed" && fyis.length && beforeMtimeMs) {
    try {
      const since = new Date(beforeMtimeMs).toISOString();
      const replies = await readMainReplies(since);
      if (mtimeOf(statePath) === beforeMtimeMs) {
        delivered = deliveredFyiIds(fyis, replies, since);
        status = "ok";
      } else {
        status = "state-changed";
        detail = "STATE.md changed during Main reply read";
      }
    } catch (err) {
      status = "read-failed";
      detail = `main-replies: ${String((err as Error).message ?? err).split("\n")[0]}`;
    }
  }
  const keep = fyis.map(fyi => fyi.id).filter(id => !delivered.includes(id));
  return { brief: buildUpdateBrief(statePath, runKey, delivered, keep, fyis), status, delivered, keep, detail };
}

// ---- the thread, as `t3 thread show --messages N --json` gives it ----

export interface ThreadMessage {
  role: string;
  runId: string;
  text: string;
}
export interface ThreadState {
  activeRunId: string | null;
  status: string;
  latestRunId: string;
  runCount: number;
  pendingRequestCount: number;
  blockedOnThreadWait: boolean;
  pendingBackgroundTasks: number;
  messages: ThreadMessage[];
}

export function parseThreadState(stdout: string): { ok: true; state: ThreadState } | { ok: false; detail: string } {
  let d: any;
  try {
    d = JSON.parse(stdout);
  } catch {
    return { ok: false, detail: "thread show did not print JSON" };
  }
  const t = d?.thread;
  if (!t || typeof t !== "object") return { ok: false, detail: "thread show has no thread" };
  const messages: any[] = Array.isArray(d.messages) ? d.messages : [];
  return {
    ok: true,
    state: {
      activeRunId: typeof t.activeRunId === "string" && t.activeRunId !== "" ? t.activeRunId : null,
      status: String(t.status ?? ""),
      latestRunId: String(t.latestRunId ?? ""),
      runCount: Number(t.runCount ?? 0),
      pendingRequestCount: Number(t.pendingRequestCount ?? 0),
      blockedOnThreadWait: t.blockedOnThreadWait === true,
      pendingBackgroundTasks: Array.isArray(t.pendingBackgroundTasks) ? t.pendingBackgroundTasks.length : 0,
      messages: messages.map((m) => ({ role: String(m?.role ?? ""), runId: String(m?.runId ?? ""), text: String(m?.text ?? "") })),
    },
  };
}

// Busy means any of: an active run, a status that is still working, a pending request, a wait on another thread, or a background task still out.
export function isThreadBusy(s: ThreadState): boolean {
  return s.activeRunId !== null || BUSY_STATUSES.includes(s.status) || s.pendingRequestCount > 0 || s.blockedOnThreadWait || s.pendingBackgroundTasks > 0;
}

// The newest message that is not the assistant's: a workflow's prompt is `system`, Michael's and a lead's turns are `user`.
export function lastPrompt(s: ThreadState): ThreadMessage | undefined {
  for (let i = s.messages.length - 1; i >= 0; i -= 1) if (s.messages[i].role !== "assistant") return s.messages[i];
  return undefined;
}

// True when no turn started after the update turn: the newest prompt is the update prompt, which carries its marker.
export function noTurnAfterNote(s: ThreadState, marker: string): boolean {
  const last = lastPrompt(s);
  return last !== undefined && last.text.includes(marker);
}

// The run that carries the fresh-context message, or undefined when it has not landed. It must be a run after the update turn.
export function freshRunId(s: ThreadState, freshMessage: string, afterUpdateRunCount: number): string | undefined {
  if (s.runCount <= afterUpdateRunCount) return undefined;
  const hit = [...s.messages].reverse().find((m) => m.role !== "assistant" && m.text.includes(freshMessage));
  return hit && hit.runId !== "" ? hit.runId : undefined;
}

// ---- the log: the rows this workflow wrote, for the consecutive-skip count and the turns since the last clear ----

export function readRows(): Array<Record<string, unknown>> {
  const file = workflowLogPath();
  if (!fs.existsSync(file)) return [];
  const rows: Array<Record<string, unknown>> = [];
  for (const line of fs.readFileSync(file, "utf8").split("\n")) {
    try {
      const row = JSON.parse(line);
      if (row && typeof row === "object") rows.push(row);
    } catch {
      // not a row
    }
  }
  return rows;
}

// Skips in a row since the last clear or failed clear. A dry run never counts, and other rows (the stall alert, skipped-disabled) are passed over.
export function countConsecutiveSkips(rows: Array<Record<string, unknown>>, threadId: string): number {
  let n = 0;
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const r = rows[i];
    if (r.workflow !== NAME) continue;
    if (threadId !== "" && r.threadId !== undefined && r.threadId !== threadId) continue;
    if (r.outcome === "coordinator-cleared" || r.outcome === "coordinator-clear-failed") break;
    if (r.outcome === "coordinator-clear-skipped" && r.reason !== "dry-run") n += 1;
  }
  return n;
}

// The run count at the last clear for this thread, or undefined when there is none.
export function lastClearedRunCount(rows: Array<Record<string, unknown>>, threadId: string): number | undefined {
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const r = rows[i];
    if (r.workflow === NAME && r.outcome === "coordinator-cleared" && (threadId === "" || r.threadId === threadId) && typeof r.runCount === "number") return r.runCount;
  }
  return undefined;
}

// ---- the prompts ----

function shQuote(p: string): string {
  return `'${p.replace(/'/g, `'\\''`)}'`;
}

export function updateMarker(runKey: string): string {
  return `[coordinator-clear:${runKey}]`;
}

export function buildUpdateBrief(statePath: string, runKey: string, delivered: string[] = [], keep: string[] = [], fyis: Fyi[] = []): string {
  const tmp = `${statePath}.tmp`;
  return [
    `${updateMarker(runKey)} Scheduled context clear: write your hand-over note now, before the clear.`,
    `Write ${statePath} in one Bash call, atomically: cat <<'STATE_EOF' > ${shQuote(tmp)} && mv ${shQuote(tmp)} ${shQuote(statePath)}`,
    `then the note, then STATE_EOF on its own line. The note is at most ${MAX_STATE_LINES} lines and holds only what T3 does not:`,
    "1. standing instructions Michael gave you in chat;",
    "2. Preserve the ## Unsent FYIs bullets verbatim unless verified below. A local or redirected digest does not count as delivery.",
    `Drop only verified FYI IDs: ${delivered.join(", ") || "none"}.`,
    `Keep intact FYI IDs: ${keep.join(", ") || "none"}. Keep all unlisted bullets too. Do not add IDs to the note.`,
    ...fyis.map(fyi => `${fyi.id}: ${fyi.text}`),
    "3. conversations in flight.",
    "No open items: those live in open-items.json and in T3. If all three sections are empty, write `# Coordinator State` and `None.`, never a blank file.",
    "Then reply with one line: `STATE updated: <line count> lines`.",
  ].join("\n");
}

export function buildFreshContextMessage(statePath: string, runKey: string): string {
  return `${updateMarker(runKey)} Fresh start after the scheduled context clear. Read your playbook (~/.local/share/agent-harness/seats/coordinator.md) and ${statePath}, then run fleet-view.`;
}

// The helper's whole job: check the thread is idle and the note was the last prompt, then send once. Its reply is `sent`, `skipped` or `failed`; the code checks the thread again after it.
export function buildSendBrief(label: string, threadId: string, runKey: string, marker: string, freshMessage: string): string {
  return [
    `Seat: Builder — ${label}`,
    "One scheduled step of the Coordinator's context clear. Do these steps in order and nothing else.",
    `1. Run in Bash: ${t3Bin()} thread show --messages ${READ_MESSAGES} --json ${threadId}`,
    `2. If thread.activeRunId is not null, or thread.status is one of ${BUSY_STATUSES.join(", ")}, or thread.pendingRequestCount is above 0, or thread.blockedOnThreadWait is true, or thread.pendingBackgroundTasks is not empty, or the last message whose role is not "assistant" does not contain ${marker}: do NOT send. Reply with exactly {"status":"skipped","detail":"new turn or busy during helper startup"}.`,
    `3. Otherwise call the t3-code tool t3_thread_send once with threadId "${threadId}", clientRequestId "coordinator-clear-${runKey}", freshContext true, and this message exactly:`,
    freshMessage,
    `4. Reply with exactly {"status":"sent","detail":"sent"}, or if the send failed {"status":"failed","detail":"<the error in one line>"}.`,
    "Make no other calls.",
  ].join("\n");
}

// ---- the thread and the flag, read by the code ----

// (Plain functions returning promises, not `async` ones: ts_loader.js rewrites `export function` only.)
export function readThreadState(threadId: string, messageLimit: number): Promise<{ ok: true; state: ThreadState } | { ok: false; detail: string }> {
  return runIntentCommand(t3Bin(), ["thread", "show", "--messages", String(messageLimit), "--json", threadId], { timeout: 30_000 }).then((res: { code: number | null; stdout: string }) => {
    if (res.code !== 0) return { ok: false as const, detail: `t3 thread show exited ${res.code ?? "without a code"}` };
    return parseThreadState(res.stdout);
  });
}

function readProjection(sql: string, options: string[] = []) {
  const db = process.env.COORDINATOR_CLEAR_DB || path.join(os.homedir(), ".t3/userdata/statev2.sqlite");
  return runIntentCommand("sqlite3", ["-readonly", "-cmd", ".timeout 3000", ...options, db, sql], { timeout: 20_000 });
}

// The `freshContext` flag T3 wrote on the run: "1" for a fresh-context run, "" for a run without it, "unreadable" when the database cannot be read. Read-only.
// It waits up to 3 s for a write lock to clear, as stewards.ts's live reads of statev2.sqlite do (`.timeout 3000`); the turn has just started, so T3 may be writing.
export function freshFlag(runId: string): Promise<string> {
  if (!/^[A-Za-z0-9%:._-]{1,300}$/.test(runId)) return Promise.resolve("unreadable");
  const sql = `SELECT coalesce(json_extract(payload_json,'$.freshContext'),'') FROM orchestration_v2_projection_runs WHERE run_id = '${runId}';`;
  return readProjection(sql).then((res) => (res.code !== 0 ? "unreadable" : res.stdout.trim()));
}

// ---- the workflow ----

const GateS = Schema.Struct({ proceed: Schema.Boolean, runKey: Schema.String, startedAtMs: Schema.Number });
const ModelS = Schema.Struct({ ok: Schema.Boolean, label: Schema.String, modelJson: Schema.String, detail: Schema.String });
const TargetS = Schema.Struct({ ok: Schema.Boolean, threadId: Schema.String, statePath: Schema.String });
const IdleS = Schema.Struct({ ok: Schema.Boolean, reason: Schema.String, beforeMtimeMs: Schema.Number });
const CheckS = Schema.Struct({ ok: Schema.Boolean, outcome: Schema.String, lines: Schema.Number, runCount: Schema.Number });
const VerdictS = Schema.Struct({ outcome: Schema.String });

workflow(
  NAME,
  {
    version: 1,
    payload: Schema.Struct({
      threadId: Schema.optionalKey(Schema.String),
      statePath: Schema.optionalKey(Schema.String),
      dryRun: Schema.optionalKey(Schema.Boolean),
      allowScratchWhenDisabled: Schema.optionalKey(Schema.Boolean),
    }),
    returns: VerdictS,
    triggers: [daily("03:00"), daily("15:00")],
  },
  Effect.fn(function* (payload, run) {
    const input = payload ?? {};

    const gate = yield* step("check-approval", { returns: GateS }, Effect.gen(function* () {
      const startedAtMs = Date.now();
      const runKey = String(run?.id || `manual-${startedAtMs}`);
      const approval = scheduleApprovalNow(NAME);
      const off = isEnvSwitchOff("STEWARD_COORDINATOR_CLEAR");
      if ((!approval.ok || off) && !isScratchBypassAllowed(input, readThreadId().threadId, defaultStatePath())) {
        const detail = off ? "STEWARD_COORDINATOR_CLEAR=0 (watchdog.env or the environment)" : approvalSkipDetail(approval.reason, stewardHostname());
        appendWorkflowRow({ workflow: NAME, action: "scheduled-run", run: runKey, outcome: "skipped-disabled", detail, duration_ms: Date.now() - startedAtMs });
        return { proceed: false, runKey, startedAtMs };
      }
      return { proceed: true, runKey, startedAtMs };
    }));
    const { runKey, startedAtMs } = gate;
    const logRow = (outcome: string, extra: Record<string, unknown> = {}) => {
      appendWorkflowRow({ workflow: NAME, action: "scheduled-run", run: runKey, outcome, duration_ms: Date.now() - startedAtMs, ...extra });
    };
    const recordSkip = (threadId: string, reason: string, extra: Record<string, unknown> = {}) => {
      logRow("coordinator-clear-skipped", { reason, threadId, ...extra });
      const consecutiveSkips = countConsecutiveSkips(readRows(), threadId);
      if (reason !== "dry-run" && consecutiveSkips >= CONSECUTIVE_SKIP_LIMIT) {
        logRow("coordinator-clear-stalled-failed", { consecutiveSkips, reason, threadId, detail: `${consecutiveSkips} consecutive coordinator-clear skips without a clear (last reason: ${reason})` });
      }
    };
    if (!gate.proceed) return { outcome: "skipped-disabled" };

    // The model is read and checked before any Coordinator turn is spent (fail closed).
    const model = yield* step("load-model", { returns: ModelS }, Effect.gen(function* () {
      try {
        const loaded = loadSeatModels();
        // The whole model, options included (effort xhigh for the builder), as stewards.ts passes its seat models.
        return { ok: true, label: loaded.builder.label, modelJson: JSON.stringify(modelOf(loaded.builder)), detail: "" };
      } catch (err) {
        const detail = String((err as Error)?.message ?? err).slice(0, 200);
        logRow("config-failed", { detail });
        return { ok: false, label: "", modelJson: "", detail };
      }
    }));
    if (!model.ok) return { outcome: "config-failed" };

    const target = yield* step("resolve-target", { returns: TargetS }, Effect.gen(function* () {
      const threadId = readThreadId(input.threadId).threadId;
      const statePath = resolveStatePath(input.statePath);
      if (threadId === "") {
        recordSkip("", "no-coordinator-thread");
        return { ok: false, threadId, statePath };
      }
      return { ok: true, threadId, statePath };
    }));
    if (!target.ok) return { outcome: "coordinator-clear-skipped" };
    const { threadId, statePath } = target;

    // Bounded retry: read the thread up to MAX_IDLE_CHECKS times, IDLE_RETRY_MS apart; go on at the first idle read.
    const idle = yield* step("wait-for-idle", { returns: IdleS }, Effect.gen(function* () {
      let reason = "busy";
      for (let i = 1; i <= MAX_IDLE_CHECKS; i += 1) {
        const st = yield* Effect.promise(() => readThreadState(threadId, READ_MESSAGES));
        if (st.ok && !isThreadBusy(st.state)) return { ok: true, reason: "", beforeMtimeMs: mtimeOf(statePath) };
        reason = st.ok ? "busy" : "thread-read-failed";
        if (i < MAX_IDLE_CHECKS) yield* Effect.promise(() => timers.setTimeout(IDLE_RETRY_MS));
      }
      recordSkip(threadId, reason, { checks: MAX_IDLE_CHECKS });
      return { ok: false, reason, beforeMtimeMs: 0 };
    }));
    if (!idle.ok) return { outcome: "coordinator-clear-skipped" };

    const marker = updateMarker(runKey);
    const freshMessage = buildFreshContextMessage(statePath, runKey);
    const FyiCheckS = Schema.Struct({
      brief: Schema.String,
      status: Schema.String,
      delivered: Schema.Array(Schema.String),
      keep: Schema.Array(Schema.String),
      detail: Schema.String,
    });
    const fyiCheck = yield* step("prepare-update-brief", { returns: FyiCheckS }, Effect.gen(function* () {
      const fyiStartedAt = Date.now();
      const result = yield* Effect.promise(() => prepareUpdateBrief(statePath, runKey, idle.beforeMtimeMs));
      appendWorkflowRow({
        workflow: NAME,
        action: "fyi-check",
        run: runKey,
        outcome: result.status,
        duration_ms: Date.now() - fyiStartedAt,
        delivered: result.delivered,
        keep: result.keep,
        ...(result.detail ? { detail: result.detail } : {}),
      });
      return result;
    }));
    const updated = yield* agent.try("update-state", { thread: { threadId }, brief: fyiCheck.brief, timeout: UPDATE_TIMEOUT });

    const check = yield* step("check-state-file", { returns: CheckS }, Effect.gen(function* () {
      if (updated.outcome !== "done") {
        recordSkip(threadId, "update-turn-failed");
        return { ok: false, outcome: "coordinator-clear-skipped", lines: 0, runCount: 0 };
      }
      const file = checkStateFile(statePath, idle.beforeMtimeMs, MAX_STATE_LINES);
      if (!file.ok) {
        recordSkip(threadId, file.reason, { lines: file.lines });
        return { ok: false, outcome: "coordinator-clear-skipped", lines: file.lines, runCount: 0 };
      }
      if (fyiCheck.keep.length) {
        const present = new Set(parseUnsentFyis(fs.readFileSync(statePath, "utf8")).map(fyi => fyi.id));
        const missing = fyiCheck.keep.filter(id => !present.has(id));
        if (missing.length) {
          recordSkip(threadId, "fyi-dropped", { lines: file.lines, missingFyis: missing });
          return { ok: false, outcome: "coordinator-clear-skipped", lines: file.lines, runCount: 0 };
        }
      }
      const st = yield* Effect.promise(() => readThreadState(threadId, READ_MESSAGES));
      if (!st.ok) {
        recordSkip(threadId, "thread-read-failed", { lines: file.lines });
        return { ok: false, outcome: "coordinator-clear-skipped", lines: file.lines, runCount: 0 };
      }
      if (isThreadBusy(st.state)) {
        recordSkip(threadId, "busy", { lines: file.lines });
        return { ok: false, outcome: "coordinator-clear-skipped", lines: file.lines, runCount: st.state.runCount };
      }
      if (!noTurnAfterNote(st.state, marker)) {
        recordSkip(threadId, "turn-after-note", { lines: file.lines });
        return { ok: false, outcome: "coordinator-clear-skipped", lines: file.lines, runCount: st.state.runCount };
      }
      if (input.dryRun === true) {
        recordSkip(threadId, "dry-run", { lines: file.lines });
        return { ok: false, outcome: "coordinator-clear-skipped", lines: file.lines, runCount: st.state.runCount };
      }
      return { ok: true, outcome: "", lines: file.lines, runCount: st.state.runCount };
    }));
    if (!check.ok) return { outcome: check.outcome };

    const sent = yield* agent.try("send-fresh-context", {
      project: SCRATCH_PROJECT,
      model: JSON.parse(model.modelJson),
      title: "coordinator-clear-send",
      timeout: SEND_TIMEOUT,
      returns: Schema.Struct({ status: Schema.Literals(["sent", "skipped", "failed"]), detail: Schema.String }),
      brief: buildSendBrief(model.label, threadId, runKey, marker, freshMessage),
    });

    const verdict = yield* step("verify-and-log", { returns: VerdictS }, Effect.gen(function* () {
      const helper = sent.outcome === "done" ? `${sent.value.status}: ${sent.value.detail}` : `${sent.outcome}: ${sent.reason ?? ""}`;
      const helperSent = sent.outcome === "done" && sent.value.status === "sent";
      let landed: string | undefined;
      let state: ThreadState | undefined;
      const polls = helperSent ? VERIFY_POLLS : 1;
      for (let i = 0; i < polls; i += 1) {
        const st = yield* Effect.promise(() => readThreadState(threadId, READ_MESSAGES));
        if (st.ok) {
          state = st.state;
          landed = freshRunId(st.state, freshMessage, check.runCount);
          if (landed) break;
        }
        if (i < polls - 1) yield* Effect.promise(() => timers.setTimeout(VERIFY_POLL_MS));
      }
      if (landed !== undefined && state !== undefined) {
        const flag = yield* Effect.promise(() => freshFlag(landed as string));
        if (flag === "1") {
          const prev = lastClearedRunCount(readRows(), threadId);
          logRow("coordinator-cleared", {
            threadId,
            lines: check.lines,
            runCount: state.runCount,
            turnsSinceLastClear: prev === undefined ? null : Math.max(0, state.runCount - prev),
            freshRunId: landed,
            ...(helperSent ? {} : { detail: `the fresh turn landed; the helper reported ${helper}` }),
          });
          return { outcome: "coordinator-cleared" };
        }
        logRow("coordinator-clear-failed", { threadId, lines: check.lines, detail: `the fresh turn landed on run ${landed} but T3 did not record it as fresh (freshContext flag: ${flag || "none"})` });
        return { outcome: "coordinator-clear-failed" };
      }
      if (sent.outcome === "done" && sent.value.status === "skipped") {
        recordSkip(threadId, "turn-after-note", { lines: check.lines, detail: helper });
        return { outcome: "coordinator-clear-skipped" };
      }
      logRow("coordinator-clear-failed", { threadId, lines: check.lines, detail: `the fresh turn did not land; helper ${helper}`.slice(0, 300) });
      return { outcome: "coordinator-clear-failed" };
    }));
    return { outcome: verdict.outcome };
  }),
);
