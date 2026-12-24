// The Coordinator's scheduled context clear (S5 of the reliability design, D7; Michael approved it on ask 1515 every 12 hours, not daily).
//
// Every 12 hours (03:00 and 15:00 Pacific) it: (1) asks the pinned Coordinator thread to rewrite its hand-over note STATE.md (at most 60 lines); (2) checks the note was written, is not empty,
// holds no open work (that stands on the board), is at most 60 lines, and that no other turn started after it; (3) sends a fresh-context turn to the same thread (`t3_thread_send` with `freshContext: true`, from a Haiku builder helper,
// because the `t3` command line has no such flag); (4) checks in code that the fresh turn landed AND that T3 recorded it as fresh (`freshContext = 1` in the run's payload); then logs one row.
// Any failed check logs `coordinator-clear-skipped` with the reason and stops. Nothing clears without a fresh note.
// Unsent notices for the owner survive the rewrite. Before (1) they are saved in STATE.md.unsent, except each one whose words stand in a message that Main posted. Before (3) any that the new note lost are put back.
// STATE.md.unsent is deleted only when STATE.md holds every notice in it. Until then the next run keeps them. A run that saves or checks notices writes a `notice-check` row; its `unsettled` counts the notices that still wait in that file.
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
const POSTED_FOR_MS = 48 * 3_600_000; // how far back Main's messages are read: four of the 12-hourly runs, so a clear that is put off still finds the notice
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

export type StateCheck = { ok: true; lines: number } | { ok: false; reason: "missing" | "stale" | "empty" | "open-work" | "too-long"; lines: number; detail?: string };

// The only parts the note may have. Words may follow the name in brackets or after a colon or a dash.
const PART = /^##[ \t]+(?:standing instructions|unsent FYIs|held threads|thread ids)\s*(?:[(:\u2013\u2014-].*)?$/i;

// The lines that do not belong in the note: every other heading, and above the first part everything but the title, blank lines and the daily look, inside a part everything but list items, their indented lines and `None.`. What a list item says is not judged.
export function strayLines(text: string): string[] {
  let inside = false;
  const stray = text.trimStart().split(/\r?\n/).filter((line, i) => {
    if (PART.test(line)) return !(inside = true);
    if (/^ {0,3}#{1,6}(?:\s|$)/.test(line)) return i > 0 || !line.startsWith("# ");
    if (line.trim() === "") return false;
    return inside ? !/^(?:[ \t]|(?:[-*+]|\d+\.)[ \t]|None\.?$)/.test(line) : !line.startsWith("Last daily look:");
  });
  return stray.length || inside ? stray : ["none of the four parts"];
}

// The note must exist, be newer than before the update turn, be non-empty, have only the allowed parts and be at most maxLines lines. Checked in that order.
export function checkStateFile(filePath: string, beforeMtimeMs: number, maxLines: number = MAX_STATE_LINES): StateCheck {
  let mtimeMs: number;
  try {
    mtimeMs = fs.statSync(filePath).mtimeMs;
  } catch {
    return { ok: false, reason: "missing", lines: 0 };
  }
  const text = fs.readFileSync(filePath, "utf8");
  const lines = countLines(text);
  const stray = strayLines(text).slice(0, 3).map((line) => line.slice(0, 60)).join(", ");
  if (mtimeMs <= beforeMtimeMs) return { ok: false, reason: "stale", lines };
  if (lines === 0) return { ok: false, reason: "empty", lines };
  if (stray) return { ok: false, reason: "open-work", lines, detail: `${stray}: Open work does not belong in the note. Put it on the board with plane-item, in the owner's words.` };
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

// ---- the unsent notices ----

const NoticesS = Schema.Struct({ ok: Schema.Boolean, brief: Schema.String, status: Schema.String, keep: Schema.Array(Schema.String) });

const UNSENT_HEADING = /^##\s+Unsent\s+FYIs\b/i;
const HEADING = /^##?\s/;
const BULLET = /^\s*(?:[-*+]|\d+[.)])\s+/;
const saysNone = (line: string): boolean => /^(?:none|nothing|n\/a)\.*$/i.test(line.replace(BULLET, "").trim());

// The entries of the note's `## Unsent FYIs` section, one line each: bullets, numbered items, or lines with no bullet. An indented line continues the entry above it. The Coordinator usually adds words to that heading, such as "(since 06:16Z)".
export function parseUnsentFyis(note: string): string[] {
  const entries: string[] = [];
  let inside = false;
  for (const line of note.split(/\r?\n/)) {
    if (HEADING.test(line)) inside = UNSENT_HEADING.test(line);
    else if (!inside) continue;
    else if (BULLET.test(line)) entries.push(line.replace(BULLET, ""));
    else if (/^\s/.test(line) && entries.length) entries[entries.length - 1] += " " + line;
    else entries.push(line);
  }
  return entries.map(words).filter((text) => text && !saysNone(text));
}

// The notices in `keep` that the note does not hold word for word.
export function lostNotices(note: string, keep: readonly string[]): string[] {
  const present = new Set(parseUnsentFyis(note));
  return keep.filter((text) => !present.has(text));
}

// The note with these notices added at the end of its unsent section, or in a new section. A section that holds notices is kept word for word; one that says only "None." is emptied first.
export function addNotices(note: string, notices: readonly string[]): string {
  const lines = note.trimEnd().split("\n");
  let start = lines.findIndex((line) => UNSENT_HEADING.test(line));
  if (start < 0) start = lines.push("## Unsent FYIs") - 1;
  const next = lines.findIndex((line, i) => i > start && HEADING.test(line));
  const end = next < 0 ? lines.length : next;
  const section = parseUnsentFyis(lines.slice(start, end).join("\n")).length ? lines.slice(start + 1, end) : [];
  while (section.length && !section[section.length - 1].trim()) section.pop();
  return [...lines.slice(0, start + 1), ...section, ...notices.map((text) => `- ${text}`), ...lines.slice(end)].join("\n") + "\n";
}

export function savedNoticesPath(statePath: string): string {
  return `${statePath}.unsent`;
}

function readIfThere(filePath: string): string {
  return fs.existsSync(filePath) ? fs.readFileSync(filePath, "utf8") : "";
}

function replaceFile(filePath: string, text: string): void {
  fs.writeFileSync(`${filePath}.new`, text);
  fs.renameSync(`${filePath}.new`, filePath);
}

const words = (text: string): string => text.trim().replace(/\s+/g, " ");

// Every message this thread's agent posted since `sinceMs`. None when T3's record cannot be read, so that every notice is kept.
export function postedSince(threadId: string, sinceMs: number): Promise<string[]> {
  return queryT3(`SELECT json_group_array(json_extract(payload_json, '$.text')) FROM orchestration_v2_projection_messages WHERE thread_id = '${threadId}' AND role = 'assistant' AND created_at >= '${new Date(sinceMs).toISOString()}';`)
    .then((out) => JSON.parse(out).map((text: unknown) => String(text ?? "")))
    .catch(() => []);
}

// Saves the notices the new note must hold: those an earlier run could not settle and those in STATE.md now, without each one Main has shown the owner. `posted` is what Main posted.
// Shown means that all its words stand together in one of those messages. That a script printed it for Main proves nothing: Main can leave a notice out or change it.
export function saveNotices(statePath: string, posted: readonly string[]): { status: string; keep: string[]; shown: string[] } {
  const messages = posted.map(words);
  const saved = savedNoticesPath(statePath);
  const all = [...new Set([...parseUnsentFyis(readIfThere(saved)), ...parseUnsentFyis(readIfThere(statePath))])];
  const shown = all.filter((text) => messages.some((message) => message.includes(text)));
  const keep = all.filter((text) => !shown.includes(text));
  if (keep.length) replaceFile(saved, addNotices("", keep));
  else fs.rmSync(saved, { force: true });
  const status = !all.length ? "none" : !keep.length ? "all-shown" : shown.length ? "some-shown" : "none-shown";
  return { status, keep, shown };
}

// Puts the lost notices back when the clear goes on (`write`), and deletes the saved copy once STATE.md holds them all. When the clear stops, STATE.md is left alone: the Coordinator still has its context.
function settleNotices(statePath: string, keep: readonly string[], write: boolean): { restored: number; unsettled: number } {
  if (!keep.length) return { restored: 0, unsettled: 0 };
  const note = readIfThere(statePath);
  const lost = lostNotices(note, keep);
  if (lost.length && write) replaceFile(statePath, addNotices(note, lost));
  const unsettled = lostNotices(readIfThere(statePath), keep).length;
  if (!unsettled) fs.rmSync(savedNoticesPath(statePath), { force: true });
  return { restored: lost.length - unsettled, unsettled };
}

const errorLine = (err: unknown): string => String((err as Error)?.message ?? err).split("\n")[0];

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

export function buildUpdateBrief(statePath: string, runKey: string, keep: readonly string[] = [], shown: readonly string[] = []): string {
  const tmp = `${statePath}.tmp`;
  return [
    `${updateMarker(runKey)} Scheduled context clear: write your hand-over note now, before the clear.`,
    `Write ${statePath} in one Bash call, atomically: cat <<'STATE_EOF' > ${shQuote(tmp)} && mv ${shQuote(tmp)} ${shQuote(statePath)}`,
    `then the note, then STATE_EOF on its own line. The note is at most ${MAX_STATE_LINES} lines and holds only what T3 does not:`,
    "1. standing instructions Michael gave you in chat, and the `Last daily look:` line as it is;",
    "2. unsent FYIs, as bullets under `## Unsent FYIs`. Drop one only when Main has posted it for the owner, word for word;",
    ...(keep.length ? ["Main is not known to have shown these, so copy each one word for word; the workflow puts back any that is missing:", ...keep.map((text) => `- ${text}`)] : []),
    // Main shows them without the Coordinator, so nobody else tells it what was shown.
    ...(shown.length ? ["Main has shown the owner these, so drop them:", ...shown.map((text) => `- ${text}`)] : []),
    "3. held threads, under `## Held threads`, and thread ids, under `## Thread ids`.",
    "Standing instructions go under `## Standing instructions`. A note with any other heading, or with other text above the first of these four headings than a `# ` title and the `Last daily look:` line, is refused. Under them, write only bullets.",
    "No open work: put it on the board with plane-item, in the owner's words, before you write the note. Write `None.` under a heading that has nothing, never a blank file.",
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

// One read of T3's database, or "unreadable". It waits up to 3 s for a write lock to clear, as stewards.ts's live reads of statev2.sqlite do (`.timeout 3000`).
function queryT3(sql: string): Promise<string> {
  const db = process.env.COORDINATOR_CLEAR_DB || path.join(os.homedir(), ".t3/userdata/statev2.sqlite");
  return runIntentCommand("sqlite3", ["-readonly", "-cmd", ".timeout 3000", db, sql], { timeout: 20_000 }).then((res: { code: number | null; stdout: string }) => (res.code !== 0 ? "unreadable" : res.stdout.trim()));
}

// The `freshContext` flag T3 wrote on the run: "1" for a fresh-context run, "" for a run without it, "unreadable" when the database cannot be read. The turn has just started, so T3 may be writing.
export function freshFlag(runId: string): Promise<string> {
  if (!/^[A-Za-z0-9%:._-]{1,300}$/.test(runId)) return Promise.resolve("unreadable");
  return queryT3(`SELECT coalesce(json_extract(payload_json,'$.freshContext'),'') FROM orchestration_v2_projection_runs WHERE run_id = '${runId}';`);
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
      const why = extra.detail ? `${reason}: ${extra.detail}` : reason; // the watchdog sends the Coordinator this reason
      if (reason !== "dry-run" && consecutiveSkips >= CONSECUTIVE_SKIP_LIMIT) {
        logRow("coordinator-clear-stalled-failed", { consecutiveSkips, reason: why, threadId, detail: `${consecutiveSkips} consecutive coordinator-clear skips without a clear (last reason: ${why})` });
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
    const notices = yield* step("prepare-update-brief", { returns: NoticesS }, Effect.gen(function* () {
      return yield* Effect.promise(() => postedSince(MAIN_THREAD_ID, Date.now() - POSTED_FOR_MS).then((posted) => saveNotices(statePath, posted)).then(
        ({ status, keep, shown }) => ({ ok: true, brief: buildUpdateBrief(statePath, runKey, keep, shown), status, keep }),
        (err) => {
          recordSkip(threadId, "notices-not-saved", { detail: errorLine(err) });
          return { ok: false, brief: "", status: "none", keep: [] as string[] };
        },
      ));
    }));
    if (!notices.ok) return { outcome: "coordinator-clear-skipped" };
    const updated = yield* agent.try("update-state", { thread: { threadId }, brief: notices.brief, timeout: UPDATE_TIMEOUT });

    const check = yield* step("check-state-file", { returns: CheckS }, Effect.gen(function* () {
      const file = updated.outcome === "done" ? checkStateFile(statePath, idle.beforeMtimeMs, MAX_STATE_LINES) : undefined;
      const lines = file?.lines ?? 0;
      let runCount = 0;
      let reason: string = !file ? "update-turn-failed" : file.ok ? "" : file.reason;
      if (!reason) {
        const st = yield* Effect.promise(() => readThreadState(threadId, READ_MESSAGES));
        if (st.ok) runCount = st.state.runCount;
        if (!st.ok) reason = "thread-read-failed";
        else if (isThreadBusy(st.state)) reason = "busy";
        else if (!noTurnAfterNote(st.state, marker)) reason = "turn-after-note";
        else if (input.dryRun === true) reason = "dry-run";
      }
      let settled = { restored: 0, unsettled: notices.keep.length };
      let detail = "";
      try {
        // An update turn that failed or timed out may still write the note later, so what the note holds now settles nothing.
        if (updated.outcome === "done") settled = settleNotices(statePath, notices.keep, !reason);
      } catch (err) {
        detail = errorLine(err);
      }
      if (!reason && (detail || settled.unsettled)) reason = "notices-not-put-back";
      appendWorkflowRow({ workflow: NAME, action: "notice-check", run: runKey, outcome: notices.status, duration_ms: Date.now() - startedAtMs, kept: notices.keep.length, ...settled, ...(detail ? { detail } : {}) });
      const said = detail || (file && !file.ok && file.detail);
      if (reason) recordSkip(threadId, reason, { lines, ...(said ? { detail: said } : {}) });
      return { ok: !reason, outcome: reason ? "coordinator-clear-skipped" : "", lines, runCount };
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
