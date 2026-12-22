// The Coordinator's scheduled context clear (S5 of the reliability design, D7; Michael approved it on ask 1515 every 12 hours, not daily).
//
// Every 12 hours (03:00 and 15:00 Pacific) it: (1) asks the pinned Coordinator thread to write its new hand-over note beside STATE.md, as STATE.md.next (at most 60 lines); (2) checks that note was written, is not empty,
// is at most 60 lines, and that no other turn started after it, then puts it in STATE.md's place; (3) sends a fresh-context turn to the same thread (`t3_thread_send` with `freshContext: true`, from a Haiku builder helper,
// because the `t3` command line has no such flag); (4) checks in code that the fresh turn landed AND that T3 recorded it as fresh (`freshContext = 1` in the run's payload); then logs one row.
// Any failed check logs `coordinator-clear-skipped` with the reason and stops. Nothing clears without a fresh note. A run that stops in (1) or (2) leaves STATE.md as it was.
// Unsent notices: unless a digest that Main ran since the last note succeeded, step (1) lists every one of them, and step (2) puts back any that the new note lost, before the note takes STATE.md's place.
// If STATE.md itself was written meanwhile, that is the newer note: it stays, gets any lost notice back, and the run stops (`note-changed`).
// One `notice-check` row a run (`failed` names a file operation that failed; the run then stops). The 60 lines are judged on the Coordinator's own text.
//
// Mechanism is in code: the approval, the env switch, the model, the waits, the checks, the verification and the logging. The helper only sends the one message.
// Every row carries `run` and `duration_ms`. The update turn's timeout comes from observed Coordinator turns (tests/t3-workflows/test_coordinator_clear.py quotes the numbers).
//
// Way back: `STEWARD_COORDINATOR_CLEAR=0` in ~/.config/agent-harness/watchdog.env (read at every run), or `enabled: false` in schedule-approvals.yaml, or `t3 workflow cancel <run id>`.
// A scratch run (payload `allowScratchWhenDisabled: true` with a thread and a state file that are not the real ones) still runs while the switch is off; the real Coordinator never can.
//
// Written so tests/t3-workflows/ts_loader.js can load it: every helper the tests call is `export function`, and the imports are the workflow_clients and seats helpers it needs.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, readThreadId, t3Bin, workflowLogPath } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { MAIN_THREAD_ID } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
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

// The note must exist, be written after `beforeMtimeMs`, be non-empty and be at most maxLines lines. Checked in that order.
export function checkStateFile(filePath: string, beforeMtimeMs: number, maxLines: number = MAX_STATE_LINES): StateCheck {
  let mtimeMs: number;
  let lines: number;
  try {
    mtimeMs = fs.statSync(filePath).mtimeMs;
    lines = countLines(fs.readFileSync(filePath, "utf8"));
  } catch {
    // Not there, or not readable.
    return { ok: false, reason: "missing", lines: 0 };
  }
  if (mtimeMs <= beforeMtimeMs) return { ok: false, reason: "stale", lines };
  if (lines === 0) return { ok: false, reason: "empty", lines };
  if (lines > maxLines) return { ok: false, reason: "too-long", lines };
  return { ok: true, lines };
}

// Where the update turn writes the new note. Not STATE.md.tmp: the Coordinator's own updates between clears use that name.
export function nextNotePath(statePath: string): string {
  return `${statePath}.next`;
}

export function mtimeOf(filePath: string): number {
  try {
    return fs.statSync(filePath).mtimeMs;
  } catch {
    return 0;
  }
}

// `status` read-failed: T3's record could not be read, so no digest is proven. `ok` false: the note itself could not be read, so its notices are unknown.
const NoticesS = Schema.Struct({ ok: Schema.Boolean, brief: Schema.String, status: Schema.Literals(["none", "digest-asked", "no-digest", "read-failed"]), keep: Schema.Array(Schema.String), detail: Schema.String });
type NoticeCheck = typeof NoticesS.Type;

const UNSENT_HEADING = /^##\s+Unsent\s+FYIs\b/i;

// The entries of the note's `## Unsent FYIs` section, one line each: bullets, numbered items, or lines with no bullet. An indented line continues the entry above it. The Coordinator usually adds words to that heading, such as "(for next digest)".
export function parseUnsentFyis(note: string): string[] {
  const bullets: string[] = [];
  let inside = false;
  for (const line of note.split(/\r?\n/)) {
    if (/^##\s/.test(line)) {
      inside = UNSENT_HEADING.test(line);
      continue;
    }
    if (!inside) continue;
    const bullet = /^\s*(?:[-*+]|\d+[.)])\s+(.*)$/.exec(line);
    if (bullet) bullets.push(bullet[1]);
    else if (/^\s/.test(line) && bullets.length) bullets[bullets.length - 1] += " " + line;
    else bullets.push(line);
  }
  return bullets.map((text) => text.trim().replace(/\s+/g, " ")).filter((text) => text && !/^(none|nothing|n\/a)\.*$/i.test(text));
}

// True when the shell command runs coordinator-digest, not when it only names it (`cat`, `command -v`, a search) or asks for its help.
export function runsDigest(command: string): boolean {
  return /(?:(?:^|;|&&|\|\||[({])\s*|\s-l?c\s+['"])coordinator-digest(?!\s+(?:-h|--help)\b)(?=$|[\s;&|)'"])/m.test(command);
}

// Puts back the notices missing from the rewritten note, under its own heading or a new one, and takes out that section's "None." line.
export function restoreNotices(note: string, keep: readonly string[]): { note: string; restored: number } {
  let inside = false;
  const lines = note.trim() === "" ? [] : note.replace(/\n*$/, "").split("\n").filter((line) => {
    if (/^##\s/.test(line)) inside = UNSENT_HEADING.test(line);
    return !(inside && /^(?:\s*[-*+]\s+)?(?:none|nothing|n\/a)\.*\s*$/i.test(line));
  });
  const present = new Set(parseUnsentFyis(lines.join("\n")));
  const missing = keep.filter((text) => !present.has(text)).map((text) => `- ${text}`);
  if (!missing.length) return { note, restored: 0 };
  const at = lines.findIndex((line) => UNSENT_HEADING.test(line));
  if (at >= 0) lines.splice(at + 1, 0, ...missing);
  else lines.push("## Unsent FYIs", ...missing);
  return { note: lines.join("\n") + "\n", restored: missing.length };
}

// Main tells the owner the notices when it runs coordinator-digest, in its own words, so the wording of its reply proves nothing. A digest run anywhere else reached nobody.
// The shell command can succeed when the digest inside it failed (`coordinator-digest || true`), so the digest's own log must hold an `ok` row, and no other kind, for the time the command ran.
// `noteMs`: when the note was last written. A digest that started before that proves nothing about what the note holds now.
async function mainGotDigest(noteMs: number): Promise<boolean> {
  const sql = `SELECT json_extract(payload_json, '$.input') AS command, json_extract(payload_json, '$.startedAt') AS startedAt, json_extract(payload_json, '$.completedAt') AS completedAt
    FROM orchestration_v2_projection_turn_items
    WHERE thread_id = '${MAIN_THREAD_ID}' AND type = 'command_execution' AND status = 'completed'
      AND julianday(updated_at) > julianday('${new Date(noteMs).toISOString()}')
      AND payload_json LIKE '%coordinator-digest%';`;
  const result = await readProjection(sql, ["-json"]);
  if (result.code !== 0) throw new Error(`sqlite3 exited ${result.code ?? "null"}`);
  const commands = (result.stdout.trim() ? JSON.parse(result.stdout) : []).filter((row: { command: unknown }) => runsDigest(String(row.command ?? "")));
  if (!commands.length) return false;
  const digests = readRows(process.env.DECISION_CLI_LOG || path.join(path.dirname(workflowLogPath()), "decision-cli.jsonl")).filter((row) => row.cmd === "coordinator-digest");
  return commands.some((command: { startedAt: string; completedAt: string }) => {
    // The log's `ts` has whole seconds, and T3 can record the command's start a second late (up to 1.04 s in Main's 12 digests of 12-21 December 2026), so a digest up to 3 s earlier is this command's.
    const during = digests.filter((row) => {
      const at = Date.parse(String(row.ts));
      return at >= noteMs && at + 3000 > Date.parse(command.startedAt) && at + Number(row.duration_ms) <= Date.parse(command.completedAt);
    });
    return during.length > 0 && during.every((row) => row.outcome === "ok");
  });
}

const errorLine = (err: unknown): string => String((err as Error)?.message ?? err).split("\n")[0];

async function checkNotices(statePath: string, runKey: string, noteMs: number): Promise<NoticeCheck> {
  let keep: string[] = [];
  try {
    keep = parseUnsentFyis(fs.readFileSync(statePath, "utf8"));
  } catch (err) {
    if ((err as { code?: string }).code !== "ENOENT") return { ok: false, brief: "", status: "read-failed", keep, detail: errorLine(err) };
  }
  let status: NoticeCheck["status"] = "none";
  let detail = "";
  if (keep.length) {
    try {
      status = mtimeOf(statePath) === noteMs && (await mainGotDigest(noteMs)) ? "digest-asked" : "no-digest";
      if (status === "digest-asked") keep = [];
    } catch (err) {
      // Unknown is not delivered: every notice is kept.
      status = "read-failed";
      detail = errorLine(err);
    }
  }
  return { ok: true, brief: buildUpdateBrief(statePath, runKey, keep), status, keep, detail };
}

// Puts the finished new note in STATE.md's place (`publish`), with every notice it lost. STATE.md is replaced in one move, so it is whole at every moment and keeps its old text when anything fails.
// `changed`: STATE.md was written since the idle check. That is the newer note, so it is not replaced; it only gets lost notices back.
function settleNote(statePath: string, beforeMtimeMs: number, publish: boolean, keep: readonly string[]): { changed: boolean; restored: number; failed: string; detail: string } {
  const next = nextNotePath(statePath);
  const now = mtimeOf(statePath);
  const changed = now !== beforeMtimeMs;
  let operation = "read";
  try {
    if (!changed && !publish) return { changed, restored: 0, failed: "", detail: "" };
    const from = changed ? statePath : next;
    const kept = restoreNotices(fs.existsSync(from) ? fs.readFileSync(from, "utf8") : "", keep);
    if (changed && !kept.restored) return { changed, restored: 0, failed: "", detail: "" };
    operation = "write";
    fs.writeFileSync(`${next}.tmp`, kept.note);
    operation = "rename";
    if (mtimeOf(statePath) !== now) throw new Error("the note was written again just now");
    fs.renameSync(`${next}.tmp`, statePath);
    return { changed, restored: kept.restored, failed: "", detail: "" };
  } catch (err) {
    return { changed, restored: 0, failed: operation, detail: errorLine(err) };
  }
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

export function readRows(file: string = workflowLogPath()): Array<Record<string, unknown>> {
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

export function buildUpdateBrief(statePath: string, runKey: string, keep: readonly string[] = []): string {
  const next = nextNotePath(statePath);
  return [
    `${updateMarker(runKey)} Scheduled context clear: write your hand-over note now, before the clear.`,
    `Write ${next} in one Bash call: cat <<'STATE_EOF' > ${shQuote(next)}`,
    `then the note, then STATE_EOF on its own line. Do not touch ${statePath} itself: the workflow puts the new note in its place once it is complete. The note is at most ${MAX_STATE_LINES} lines and holds only what T3 does not:`,
    "1. standing instructions Michael gave you in chat;",
    "2. unsent FYIs, as bullets under `## Unsent FYIs`. Drop one only when a digest that Main asked for has shown it;",
    ...(keep.length ? ["No digest that Main asked for is on record since your last note, so treat all of these as unsent. Copy each one word for word; the workflow puts back any that is missing:", ...keep.map((text) => `- ${text}`)] : []),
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
const IdleS = Schema.Struct({ ok: Schema.Boolean, reason: Schema.String, beforeMtimeMs: Schema.Number, idleAtMs: Schema.Number });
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
        if (st.ok && !isThreadBusy(st.state)) return { ok: true, reason: "", beforeMtimeMs: mtimeOf(statePath), idleAtMs: Date.now() };
        reason = st.ok ? "busy" : "thread-read-failed";
        if (i < MAX_IDLE_CHECKS) yield* Effect.promise(() => timers.setTimeout(IDLE_RETRY_MS));
      }
      recordSkip(threadId, reason, { checks: MAX_IDLE_CHECKS });
      return { ok: false, reason, beforeMtimeMs: 0, idleAtMs: 0 };
    }));
    if (!idle.ok) return { outcome: "coordinator-clear-skipped" };

    const marker = updateMarker(runKey);
    const freshMessage = buildFreshContextMessage(statePath, runKey);
    const notices = yield* step("prepare-update-brief", { returns: NoticesS }, Effect.gen(function* () {
      const found = yield* Effect.promise(() => checkNotices(statePath, runKey, idle.beforeMtimeMs));
      if (!found.ok) recordSkip(threadId, "note-read-failed", { detail: found.detail });
      return found;
    }));
    if (!notices.ok) return { outcome: "coordinator-clear-skipped" };
    const updated = yield* agent.try("update-state", { thread: { threadId }, brief: notices.brief, timeout: UPDATE_TIMEOUT });

    const check = yield* step("check-state-file", { returns: CheckS }, Effect.gen(function* () {
      // Only a turn that finished wrote a whole note, and only one written since the idle check is this run's: a STATE.md.next left by an earlier run is `stale`.
      const file = updated.outcome === "done" ? checkStateFile(nextNotePath(statePath), idle.idleAtMs) : undefined;
      const lines = file?.lines ?? 0;
      let reason: string = !file ? "update-turn-failed" : file.ok ? "" : file.reason;
      let runCount = 0;
      if (reason === "") {
        const st = yield* Effect.promise(() => readThreadState(threadId, READ_MESSAGES));
        if (!st.ok) reason = "thread-read-failed";
        else {
          runCount = st.state.runCount;
          if (isThreadBusy(st.state)) reason = "busy";
          else if (!noTurnAfterNote(st.state, marker)) reason = "turn-after-note";
          else if (input.dryRun === true) reason = "dry-run";
        }
      }
      const { changed, restored, failed, detail } = settleNote(statePath, idle.beforeMtimeMs, reason === "", notices.keep);
      if (changed && reason !== "update-turn-failed") reason = "note-changed";
      if (failed) reason = `note-${failed}-failed`;
      const why = detail || notices.detail;
      appendWorkflowRow({ workflow: NAME, action: "notice-check", run: runKey, outcome: notices.status, duration_ms: Date.now() - startedAtMs, kept: notices.keep.length, restored, ...(failed ? { failed } : {}), ...(why ? { detail: why } : {}) });
      if (reason === "") return { ok: true, outcome: "", lines, runCount };
      recordSkip(threadId, reason, { lines, ...(detail ? { detail } : {}) });
      return { ok: false, outcome: "coordinator-clear-skipped", lines, runCount };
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
