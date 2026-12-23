import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { runCommand as runIntentCommand } from "../agent_check/intent-check.ts";
import type { RelayRead } from "./ask-owner.ts";
import { appendWorkflowRow, isRelayTarget, readThreadId, relayReplyProblem, relayReplySql, sendToThread, sqlQuote, sqliteBin, t3DbPath } from "./ask-owner.ts";
import { trackGates } from "./stalled-items.ts";
import { loadK8sStewards, stewardState } from "./k8s-stewards.ts";
import type { K8sStewardSpec, StewardState } from "./k8s-stewards.ts";
import { approvalsPath, scheduleApproval, scheduleApprovalNow, stewardHostname, readWatchdogEnv as watchdogEnvFile, isEnvSwitchOff as watchdogCheckOff } from "./schedule-approval.ts";
import { LOG_PATH, DAY_MS, DAILY_SLACK_MS, appendWorkflowLog, checkPath, runCommandResult, lastLineOf, readLines, rowTime } from "./scheduled-runtime.ts";

// ---- watchdog-hourly: crash-aware, deterministic scan first, cheap semantic triage only when something fired (F1.3) ----

// The scan runs every ten minutes (the workflow keeps its old name, `watchdog-hourly`, because the logs and the approvals file read it). The window is one period plus two
// minutes of overlap: the trigger drifts by seconds, and a failure logged in the gap between two scans must not be missed. The overlap means a row can be seen by two scans, so the row-based sources
// (workflow failures, trace crashes) remember the rows they counted (`alerted.rows`) and count each row once.
const WATCHDOG_PERIOD_MS = 600_000;
const WATCHDOG_WINDOW_MS = WATCHDOG_PERIOD_MS + 120_000;
// Agent-check errors are a rate (5 or more), not single events, so they keep the old one-hour window: a 12-minute window would raise the bar five times. One episode is one alert (`alerted.agentCheck`).
const AGENT_CHECK_WINDOW_MS = 3_600_000 + 120_000;
const AGENT_CHECK_ERROR_THRESHOLD = 5;
const MAX_TRACE_FILES = 20; // server.trace.ndjson plus rotated siblings .1 ... .20; T3 rotates every 10-13 minutes, so the 12-minute window spans one or two files
// Only a real defect counts as a server crash: routine failures (a missing workspace, git, favicon, a signed-out forge) do not.
// T3's spans carry `exit.cause` as a stack-trace string; an Effect cause object is searched as JSON.
const TRACE_DEFECT_MARKER = /"_tag"\s*:\s*"Die"|\bDefect\b|UnhandledPromiseRejection|uncaughtException|\bFatal\b|^(?:TypeError|ReferenceError|RangeError):/m;
const TRIAGE_SEVERITIES = ["info", "warn", "critical"];
const TRIAGE_ACTIONS = ["ack", "investigate", "disable-all", "upgrade-model"];
const MAX_DETAIL_LINES = 20;

export interface Candidates {
  mainAlerts: number;
  agentCheckErrors: number;
  workflowFailures: number;
  failureIds?: string[];
  crashedRuns: number;
  // Not sent to triage and not part of the candidate count (they are already in workflowFailures): a notice that could not be delivered, or a run with no Coordinator thread to tell. Each is a line in `stuck`.
  notifyFailures: number;
  traceErrors: number;
  // Plane work-item sync: a source (github, ticktick) whose newest attempt shows `consecutive_failures >= 2`, and a log that stopped being written.
  planeSyncFailures: number;
  planeSyncStale: number;
  // A T3 environment link (any link `t3 environment list` shows, whatever any config says) that is within 5 days of its expiry.
  linksExpiring: number;
  // A scheduled workflow approved on this host whose last row in workflows.jsonl is older than its period plus slack.
  missedWakes: number;
  // A pull request whose latest recheck the review workflow logged as going in circles.
  churnAlerts: number;
  // A schedule this host would run (`enabled: true`, on the host list) whose approval has no `approved_by` or no `approved_at` date: it is refused, and says so here, not as a silent off switch.
  incompleteApprovals: number;
  // T3's own state: a non-workflow thread whose run is open and silent with nothing explaining the wait, a subagent still "running" whose parent has no open run,
  // and the Kubernetes Discord stewards (a replica, pod or restart fault, a workload that is gone, or a cluster that cannot be read).
  stalledThreads: number;
  // A failed read of T3's state (no sqlite3, no database, a timeout or a query error), counted from the second failed read in a row. Never a stalled thread.
  threadCheckFailures: number;
  // The failed reads in a row (scan row only: never sent to triage, never journaled).
  threadCheckStreak: number;
  orphanSubagents: number;
  stewardFaults: number;
  threadsInfo: string;
  stewardsInfo: string;
  // Quiet threads (see collectQuiet). Never part of the candidate count and never sent to triage: `quietInfo` is the scan row's line, `quietThreads` every selected thread, `quietToJudge` the ones judged this tick,
  // `quietItems` their ids (what the judge step reads), `quietLeft` the reported threads that left the selection this tick (written as rows after the alerted file is saved).
  quietInfo: string;
  quietThreads: number;
  quietToJudge: number;
  quietItems: QuietItem[];
  quietLeft: QuietLeft[];
  // New read errors only. One that lasts is told once and counted in ongoingSourceErrors until a good read clears it.
  sourceErrors: number;
  ongoingSourceErrors?: number;
  ledgerTimeouts?: number;
  // This scan reports that the relay's replies cannot be read (counted in crashedRuns): the notices that were open then. See RELAY_READ_TRIES for when it stops another report.
  relayUnreadable?: string[];
  // Ledger workstreams: sources read, and items in them. Not a liveness flag.
  livenessSources: number;
  // I1 observability: each liveness source's status in this scan (ledger=ok|missing|error), or not-read when the switch is off.
  sourceStatus: string;
  livenessItems: number;
  livenessFlagged: number;
  // Every failed read-back at 30 minutes, a card's own included. Only the part that is not a card's can open a card (candidateCountOf).
  readbackFailures: number;
  // The card's own read-backs, counted within readbackFailures. Measured on the scan row, never a candidate: a card about a card would start a loop.
  cardReadbackFailures: number;
  // Failed sends and failed read-backs of a card's own notice (kind watchdog-alert). A diagnostic on the scan row, never a candidate.
  cardNoticeFailures: number;
  details: string[];
  // The lines that name one thing that stopped, or is about to, and that nothing else reports: a stalled thread, an orphaned subagent, a missed wake, a refused schedule, a steward that is down,
  // a board sync that stopped, a T3 link about to expire, a notice nobody got, a failed T3 run, a check or a source of this watchdog that does not work. Each is new in this scan. The Coordinator gets them as one message.
  stuck: string[];
  // What the Coordinator should have been told and was not: one line per thing named in a liveness or stuck-work notice that was not sent, or was not confirmed after its one retry.
  // The owner gets them on a card at once. Another message would only be lost the same way.
  lostNotices: string[];
  // The `stuck` and `lostNotices` lines that an earlier scan found and nobody was told, because that scan stopped (see Untold).
  carriedOver?: number;
  // A new gap between merges (see mergeGapLine). Not a candidate: it is one line for the Coordinator, so no model judges it and the owner gets no card.
  mergeGap?: MergeGap;
}

// The watchdog tells the Coordinator when this many pull requests are open and not drafts, and nothing has merged for this many hours. Both settings are here.
const MERGE_GAP = { hours: 3, openPullRequests: 3 };
export interface MergeGap { line: string; lastMerge: string }
export interface MergeFacts { open: number; lastMerge: string }
// `told` is the last merge before the gap that was told last. The same gap is told once; a later merge starts a new one.
export function mergeGapDue(facts: MergeFacts, now: number, told = ""): boolean {
  const last = Date.parse(facts.lastMerge);
  return facts.open >= MERGE_GAP.openPullRequests && now - last >= MERGE_GAP.hours * 3_600_000 && !(Date.parse(told) >= last);
}
export function mergeGapLine(facts: MergeFacts, now: number, lastTry: string): string {
  const at = (iso: string) => `${iso.slice(0, 16).replace("T", " ")} UTC`;
  const hours = ((now - Date.parse(facts.lastMerge)) / 3_600_000).toFixed(1);
  return `nothing has merged in dotfiles since ${at(facts.lastMerge)} (${hours} hours), and ${facts.open} pull requests are open and not drafts. The last test run, review or merge attempt was at ${at(lastTry)}. Write what holds them up at the top of the table of open pull requests: fix it or accept it, with the reason.`;
}

function emptyCandidates(): Candidates {
  return { mainAlerts: 0, sourceStatus: "ledger=not-read", livenessSources: 0, livenessItems: 0, livenessFlagged: 0, readbackFailures: 0, cardReadbackFailures: 0, cardNoticeFailures: 0, sourceErrors: 0, agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, churnAlerts: 0, incompleteApprovals: 0, stalledThreads: 0, threadCheckFailures: 0, threadCheckStreak: 0, orphanSubagents: 0, stewardFaults: 0, threadsInfo: "", stewardsInfo: "", quietInfo: "", quietThreads: 0, quietToJudge: 0, quietItems: [], quietLeft: [], details: [], stuck: [], lostNotices: [] };
}

function noteStuck(found: Candidates, ...lines: string[]): void {
  found.details.push(...lines);
  found.stuck.push(...lines);
}

// The notices that name stopped work. The others are not listed: a card about a card would loop, and the quiet, open-items and Main notices repeat what is told elsewhere.
const STOPPED_WORK_KINDS = new Set(["liveness", "stuck-work"]);
function noteLostNotice(found: Candidates, kind: string, items: string[], unseen = false): void {
  if (!STOPPED_WORK_KINDS.has(kind)) return;
  const lines = items.length === 0 ? [`a ${kind} notice`] : items.map((item) => (kind === "liveness" ? `${item} stalled or is past its hold` : item));
  if (unseen) lines[0] = `sent and never seen, so it may have cleared since: ${lines[0]}`;
  noteNotReceived(found, lines);
}
function noteNotReceived(found: Candidates, lines: string[]): void {
  found.lostNotices.push(...lines);
  found.details.push(...lines.map((line) => `not received by the Coordinator: ${line}`));
}

const PLANE_SYNC_SOURCES = ["github", "ticktick"];
const PLANE_SYNC_FAILURE_STREAK = 2;
const PLANE_SYNC_STALE_MS = 6 * 3_600_000;
const PLANE_SYNC_TAIL_BYTES = 512 * 1024;
const ACTION_LOG_TAIL_BYTES = 512 * 1024;
const LINK_EXPIRY_ALERT_MS = 5 * 86_400_000;

// Gate tracking (gate mover B1): records every open gate in open-items.json and sends nothing. Run inside scan-recent-logs; the result is the optional `gates` field.
async function trackGatesNow(): Promise<{ ran: boolean; ok: boolean; trackedAt: string; waitingThreads: string[] }> {
  const p = commonPaths();
  const r = await trackGates(watchdogNow(), {
    runCmd: runIntentCommand,
    t3Bin: p.t3Bin,
    openItemsBin: process.env.WATCHDOG_OPEN_ITEMS_BIN || path.join(os.homedir(), ".local/bin/open-items"),
    appendWorkflowRow,
    openItemsPath: p.openItemsPath,
    coordinatorThreadId: readThreadId().threadId,
  });
  return { ran: r.ran, ok: r.ok, trackedAt: r.trackedAt, waitingThreads: r.waitingThreads };
}

// Every path and command can be replaced by an env var, so tests run the whole watchdog without the real T3 server, trace or OpenRouter.
// The public Main thread id, the same value as MAIN_THREAD_ID in decision.ts. tests/replays/obl-open/run.sh fails if the two differ.
const MAIN_THREAD_ID = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf";
export { MAIN_THREAD_ID };
function watchdogPaths(defaultLedger: string, defaultState: string) {
  return {
    ...commonPaths(),
    ledgerBin: process.env.WATCHDOG_LEDGER_BIN || defaultLedger,
    stateFile: process.env.COORDINATOR_STATE_FILE || defaultState,
  };
}

function commonPaths() {
  const agentCheckBin = process.env.WATCHDOG_AGENT_CHECK_BIN || path.join(os.homedir(), ".local/bin/agent-check");
  return {
    agentCheckLog: path.join(path.dirname(LOG_PATH), "agent-check.jsonl"),
    t3Bin: process.env.WATCHDOG_T3_BIN || path.join(os.homedir(), ".local/bin/t3"),
    t3ListFile: process.env.WATCHDOG_T3_LIST_FILE || "",
    tracePath: process.env.WATCHDOG_TRACE_PATH || path.join(os.homedir(), ".t3/userdata/logs/server.trace.ndjson"),
    agentCheckBin,
    triageBin: process.env.WATCHDOG_TRIAGE_BIN || agentCheckBin,
    quietBin: process.env.WATCHDOG_QUIET_BIN || agentCheckBin,
    planeSyncLog: process.env.PLANE_SYNC_LOG || path.join(path.dirname(LOG_PATH), "plane-sync.jsonl"),
    t3EnvListFile: process.env.WATCHDOG_T3_ENV_LIST_FILE || "",
    alertedPath: path.join(path.dirname(LOG_PATH), "watchdog-alerted.json"),
    t3Db: t3DbPath(),
    sqliteBin: sqliteBin(),
    kubectlBin: process.env.WATCHDOG_KUBECTL_BIN || "kubectl",
    opBin: process.env.WATCHDOG_OP_BIN || "op",
    agentsRegister: process.env.WATCHDOG_AGENTS_REGISTER || path.join(os.homedir(), ".local/share/agent-harness/agents.json"),
    // Open items (S1): the shared file, and two test seams for T3's paused-run list and decision-card list (a file instead of `t3 workflow ... --json`).
    openItemsPath: path.join(path.dirname(LOG_PATH), "open-items.json"),
    t3PausedListFile: process.env.WATCHDOG_T3_PAUSED_LIST_FILE || "",
    t3QuestionsFile: process.env.WATCHDOG_T3_QUESTIONS_FILE || "",
  };
}


// A failed run of a workflow: its own "...-failed" outcomes (turn-failed, add-failed, publish-failed: timeout), a refusal, or a corrupt threads file.
function isWorkflowFailureOutcome(outcome: string): boolean {
  return outcome.endsWith("-failed") || outcome.startsWith("publish-failed") || outcome.startsWith("refused-") || outcome === "threads-file-corrupt";
}

// Runs a command without blocking the event loop. T3 runs these workflows on its own server's single Node event loop, and `t3 workflow list`
// calls back into that same server over HTTP: a blocking execFileSync would deadlock it. Rejects on non-zero exit and on timeout.
// The timeout is a plain setTimeout that kills the child, so a test that owns setTimeout decides when it fires.
export function runText(bin: string, args: string[], opts: { timeout: number; input?: string }): Promise<string> {
  return new Promise((resolve, reject) => {
    let timedOut = false;
    const child = execFile(bin, args, { encoding: "utf8", maxBuffer: 8 * 1024 * 1024 }, (err, stdout) => {
      clearTimeout(timer);
      if (err) reject(timedOut ? new Error(`${path.basename(bin)} timed out after ${opts.timeout} ms`) : err); // a timeout settles when the killed child has really gone
      else resolve(String(stdout));
    });
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill();
    }, opts.timeout);
    child.stdin?.on("error", () => {}); // a command that exits before reading its input is reported by its exit code
    child.stdin?.end(opts.input ?? "");
  });
}

// Which T3 workflow runs are waiting on the owner. `--json` gives an array of runs; the plain-text form ("<id> <status> <name>") is kept for tests and old servers.
// "failed" counts. "paused" does not: a paused run is an open item (stalled-items.ts), told to its owner first and laddered to Michael at 12 h. "waiting" does not: a run blocked on an ask shows as `waiting` with the
// ask's name as its `detail` (read from `t3 workflow list --json`), and counting it would raise a new alert on every scan while any card sat unanswered. A `paused` run whose `detail` names an ask this workflow's
// wrapper notified and nobody has answered is the same expected wait (`pending`, see pendingAsks), and processOpenItems leaves it out too.
interface RunRow {
  id: string;
  status: string;
  name: string;
  detail: string;
  pauses: string; // T3's count of pauses of this run: a run that resumes and pauses again has a higher one
}
function parseRuns(text: string): RunRow[] {
  const rows: RunRow[] = [];
  const trimmed = text.trim();
  if (trimmed.startsWith("[")) {
    const parsed = JSON.parse(trimmed);
    if (!Array.isArray(parsed)) throw new Error("`t3 workflow list --json` did not return an array");
    for (const run of parsed) {
      if (!run || typeof run !== "object") continue;
      rows.push({ id: String(run.id ?? run.runId ?? ""), status: String(run.status ?? ""), name: String(run.workflow ?? run.name ?? "?"), detail: typeof run.detail === "string" ? run.detail : "", pauses: String(run.pauses ?? "") });
    }
  } else if (trimmed && trimmed.startsWith("{")) {
    throw new Error("`t3 workflow list --json` did not return an array");
  } else {
    for (const line of text.split("\n")) {
      const [id, status, name] = line.trim().split(/\s+/);
      if (id) rows.push({ id, status: status ?? "", name: name ?? "?", detail: "", pauses: "" });
    }
  }
  return rows;
}

// The asks a wrapper has opened and nobody has answered yet: `workflow|ask` -> how many. Read from the end of workflows.jsonl (an ask can wait longer than the scan window).
const PENDING_TAIL_BYTES = 4 * 1024 * 1024;
function pendingAsks(): Map<string, number> {
  const pending = new Map<string, number>();
  if (!fs.existsSync(LOG_PATH)) return pending;
  const size = fs.statSync(LOG_PATH).size;
  const fd = fs.openSync(LOG_PATH, "r");
  let text = "";
  try {
    const start = Math.max(0, size - PENDING_TAIL_BYTES);
    const buf = Buffer.alloc(size - start);
    fs.readSync(fd, buf, 0, buf.length, start);
    text = buf.toString("utf8");
  } finally {
    fs.closeSync(fd);
  }
  for (const line of text.split("\n")) {
    if (!line.includes('"ask-owner"')) continue;
    try {
      const row = JSON.parse(line);
      const named = row["ask"]; // the ask's name, a field of the wrapper's rows (written as an index: the static ban on T3 `ask` refuses the bare word)
      if (row.stage !== "ask-owner" || typeof named !== "string") continue;
      const key = `${row.workflow}|${named}`;
      if (row.outcome === "ask-notified") pending.set(key, (pending.get(key) ?? 0) + 1);
      else if (row.outcome === "ask-answered") pending.set(key, Math.max(0, (pending.get(key) ?? 0) - 1));
    } catch {
      // a damaged line (or the first, cut one) is skipped
    }
  }
  return pending;
}

// Only failed runs are stuck here. A paused run is an open item (stalled-items.ts, processOpenItems): it is told to its owner and laddered there, not counted here.
function stuckRuns(text: string): RunRow[] {
  return parseRuns(text).filter((r) => r.id && r.status === "failed");
}
const describeRun = (r: RunRow) => `run ${r.name} ${r.id.slice(0, 8)} is ${r.status}`;
// Preserve distinctions omitted from public descriptions without journaling private details.
const failureDigest = (key: string) => createHash("sha256").update(key).digest("hex");

// One alert per stuck run: a run already alerted at its current state is not counted again. Its id stays in `alerted.runs` while the failed run is listed, and is dropped when the run
// leaves the list (resumed, cancelled, finished) or its status, pause count or failure detail changes, so the next stuck state alerts again.
export function newStuckRuns(rows: RunRow[], alerted: Alerted, found: Candidates): void {
  const live = new Set(rows.map((r) => r.id));
  for (const id of Object.keys(alerted.runs)) if (!live.has(id)) delete alerted.runs[id];
  for (const r of rows) {
    const state = `${r.status}|${r.pauses}|${r.detail}`;
    if (alerted.runs[r.id] === state) continue;
    alerted.runs[r.id] = state;
    found.crashedRuns += 1;
    (found.failureIds ??= []).push(failureDigest(`run|${r.id}|${state}`));
    noteStuck(found, describeRun(r));
  }
}

// Counts each log row once across overlapping scans. `key` identifies a row; the keys of rows older than the cutoff are dropped.
function firstSight(alerted: Alerted, key: string, at: number): boolean {
  if (alerted.rows[key] !== undefined) return false;
  alerted.rows[key] = String(at);
  return true;
}
function pruneRows(alerted: Alerted, cutoff: number): void {
  for (const [key, at] of Object.entries(alerted.rows)) if (!(Number(at) >= cutoff)) delete alerted.rows[key];
}
// A repeated failure (the same workflow, stage, outcome and detail, whatever the time or run) is one alert, not one per retry. Its key is remembered until it has gone unseen for FAILURE_REARM_MS: every sighting
// refreshes it, so a failure retried every 30 minutes never alerts again, while one that stopped and came back 2 hours later does. (Clearing it by scan would alert on every retry: the window is 12 minutes.)
const FAILURE_REARM_MS = 2 * 3_600_000;
function pruneFailures(alerted: Alerted, now: number): void {
  for (const [key, at] of Object.entries(alerted.failures)) if (!(Number(at) >= now - FAILURE_REARM_MS)) delete alerted.failures[key];
}

// A run whose notice went to nobody. It may be waiting unseen.
const isLostNotice = (row: Record<string, unknown>): boolean => row.outcome === "notify-thread-failed" || (row.stage === "ask-owner" && row.outcome === "notify-failed");
const CLEAR_STALLED = "coordinator-clear-stalled-failed";
// What makes two failure rows the same failure: workflow, stage, outcome and detail, with no time and no run. A row with no detail therefore matches every run of that workflow with the same stage and outcome.
// Two kinds are told to the Coordinator and have a name that lasts, so their detail (an error text, a count) is left out: a lost notice is its run and question, since each run waits on its own; a stuck clear is one thing.
export function failureKey(row: Record<string, unknown>): string {
  const what = isLostNotice(row) ? `${row.run ?? ""}|${row["ask"] ?? ""}` : row.outcome === CLEAR_STALLED ? "" : row.detail ?? "";
  return `${row.workflow ?? ""}|${row.stage ?? ""}|${row.outcome ?? ""}|${what}`;
}
// With `once`, a row already counted by an earlier scan (its key is in `alerted.rows`) is skipped, so the overlap between two scans does not count it twice.
function scanJsonl(file: string, cutoff: number, isCandidate: (row: Record<string, unknown>) => boolean, describe: (row: Record<string, unknown>) => string, once?: { alerted: Alerted; prefix: string; repeatKey?: (row: Record<string, unknown>) => string }): { count: number; details: string[]; failureIds: string[] } {
  let count = 0;
  const details: string[] = [];
  const failureIds: string[] = [];
  for (const line of readLines(file)) {
    let row: Record<string, unknown>;
    try {
      row = JSON.parse(line);
    } catch {
      continue; // a half-written or foreign line is not a failure row
    }
    if (!row || typeof row !== "object") continue;
    if (rowTime(row) >= cutoff && isCandidate(row)) {
      if (once && !firstSight(once.alerted, `${once.prefix}|${row.utc}|${failureKey(row)}`, rowTime(row))) continue;
      if (once?.repeatKey) {
        const identity = once.repeatKey(row);
        const key = `${once.prefix}|${identity}`;
        const seen = once.alerted.failures[key];
        once.alerted.failures[key] = String(seen === undefined ? rowTime(row) : Math.max(Number(seen) || 0, rowTime(row)));
        if (seen !== undefined) continue; // the same failure as one already alerted: refreshed, not counted
        failureIds.push(failureDigest(identity));
      } else {
        // A rate alert shows just one example. Keep the other rows private.
        failureIds.push(failureDigest(line));
      }
      count += 1;
      details.push(describe(row));
    }
  }
  return { count, details, failureIds };
}

// A trace line's time in ms: T3's spans carry nanosecond timestamps; a plain ISO `utc`/`timestamp` is accepted too.
function traceTime(row: Record<string, unknown>): number {
  const nano = row.endTimeUnixNano ?? row.startTimeUnixNano;
  if ((typeof nano === "string" && nano !== "") || typeof nano === "number") {
    try {
      return Number(BigInt(nano) / 1_000_000n);
    } catch {
      return Number.NaN;
    }
  }
  return Date.parse(String(row.utc ?? row.timestamp ?? row.time ?? ""));
}

// The trace file and its rotated siblings (.1 ... .20) that were written to inside the window; a file last written before the cutoff holds nothing newer.
function traceFilesInWindow(tracePath: string, cutoff: number): string[] {
  const files: string[] = [];
  for (const file of [tracePath, ...Array.from({ length: MAX_TRACE_FILES }, (_, i) => `${tracePath}.${i + 1}`)]) {
    try {
      if (fs.statSync(file).mtimeMs >= cutoff) files.push(file);
    } catch {
      // not there: fewer rotations than the maximum
    }
  }
  return files;
}

// A T3 `effect-span` row that ended in a defect. The exit is checked first: a Success span whose attributes mention an error is not a crash.
function isTraceCrash(row: unknown): boolean {
  if (!row || typeof row !== "object") return false;
  const exit = (row as { exit?: { _tag?: unknown; cause?: unknown } }).exit;
  if (!exit || typeof exit !== "object" || exit._tag !== "Failure") return false;
  const cause = exit.cause ?? exit;
  return TRACE_DEFECT_MARKER.test(typeof cause === "string" ? cause : JSON.stringify(cause));
}

// Lines a scan found that are not yet in a message or on a card. The marks in Alerted are saved before anything is sent, so a scan that stops in between would leave them told to nobody.
// They are saved in the same write as the marks (saveScan), the next scan takes them again (takeUntold), and they go once they were sent or are on the card (dropUntold). A stop can repeat a line. It cannot lose one, also when another scan saves in between.
interface Untold {
  main: string[];
  stuck: string[];
  lostNotices: string[];
}

// What the watchdog already alerted on, so one fault raises one alert and not one a scan. Keys: `plane` (source -> the `ts` of the row that showed the streak), `planeStale` (the newest `ts` of a stale log),
// `wake` (workflow -> its last row's utc, or "never"), `link` (environment id -> the expiresAt alerted), `seen` (workflow -> when the watchdog first saw it approved with no row, the start of its grace),
// `approval` (schedule -> "incomplete" once alerted: it is enabled here but has no approved_by or approved_at), `runs` (T3 run id -> the `status|pauses|detail` it was alerted at: a failed run that stays failed is one
// alert, not one per scan), `rows` (a counted log row's key -> its time in ms: a row inside the overlap of two scans is counted once), `agentCheck` ("active" while an agent-check error episode, 5 or more in an hour, is alerted),
// `threads` (`<thread id>|<run id>` of a stalled thread, or "unavailable" while T3's state cannot be read -> the detail alerted), `orphans` (subagent id -> detail), `stewards` (`<steward>|<fault>`, or "cluster" while the cluster
// cannot be read -> the detail alerted), `failures` (a repeated workflow failure's key -> when it was last seen, in ms).
// A fault that clears removes its key, so the next one alerts again. The scan row is still logged on every scan.
interface Alerted {
  sourceErrors: Record<string, string>;
  // A check of this watchdog that does not work -> its error when it was told. Told once until the check works again.
  crashes: Record<string, string>;
  main: Record<string, string>;
  plane: Record<string, string>;
  planeStale: string;
  wake: Record<string, string>;
  link: Record<string, string>;
  seen: Record<string, string>;
  approval: Record<string, string>;
  runs: Record<string, string>;
  rows: Record<string, string>;
  agentCheck: string;
  threads: Record<string, string>;
  // Failed thread-check reads in a row (see scanThreads). Reads as 0 when the file has none.
  threadFailStreak: number;
  orphans: Record<string, string>;
  stewards: Record<string, string>;
  failures: Record<string, string>;
  // Quiet threads: `quiet` (thread id -> the key `<message id>|<step>` it was judged at, that message id and the verdict word) and `quietTries` (thread id -> its failed judge calls, see recordQuietFailure).
  quiet: Record<string, QuietEntry>;
  quietTries: Record<string, QuietTries>;
  // L1 liveness: ledger item id -> the evidence (missing-handoff and its tasks) last alerted. An unchanged flag raises no second notice.
  liveness: Record<string, string>;
  // Hold id -> first seen in ms, optionally prefixed by owner:<park event ms>| for ledger holds.
  // released:state:<id> -> last observed release in ms, retained across later parks.
  holdAnchor: Record<string, string>;
  // L2-L3: ledger item id -> when its flag was first seen (ISO), and -> when its one Main escalation was attempted (ISO).
  liveSince: Record<string, string>;
  mainEscalated: Record<string, string>;
  // B1 receipts (Trust 2.2a): one record per watchdog send, written by deliverNotice and read back by readbackPass. Optional, so a state file from before this change still loads.
  deliveries?: DeliveryRecord[];
  untold: Untold;
  // Liveness false alerts (Trust 2.2a): item -> the alert episode (ISO) its false-alert row was written for. Removed when the item clears.
  liveFalse: Record<string, string>;
}

// B1 receipts (Trust 2.2a). A send is saved with its destination, marker, send time, attempt and pre-send anchor, then read back on later scans.
// `anchor` is the newest message before the send ("anchor", matched by run id and text hash), "empty" for a successful read of an empty thread, or "unknown" when the pre-send read failed (such a send never confirms).
type DeliveryAnchor = "anchor" | "empty" | "unknown" | "off";
interface DeliveryRecord {
  kind: string;
  dest: string;
  marker: string;
  sentAt: number;
  attempt: number;
  // "sent": a send with read-back off (nothing to read back). "pending": a send awaiting its read-back.
  outcome: "pending" | "sent" | "not-sent" | "confirmed" | "readback-failed" | "superseded";
  anchor: DeliveryAnchor;
  anchorRunId: string;
  anchorSha: string;
  // The full text, kept only while its one retry may still need it (a pending first attempt). Empty otherwise.
  body: string;
  // 1 when the text was cut to the cap, and the path of its full text. Set on every send.
  noticeCut?: number;
  fullPath?: string;
  // false for a send made during a scan: sweepDeliveries counts its failure once, in that scan. true for a send made after the scan row: its failure is counted on its own log row, and no later scan counts it.
  // A record with no such field predates this, and is not counted again.
  counted?: boolean;
  // false until the next scan counts the cut notice (sweepDeliveries). With no such field, it counts only while `counted` is false (a record from before this field).
  cutCounted?: boolean;
  // "approval": sent by a watchdog that may not run (scanOwnIncompleteApproval), which follows up these and no others.
  subject?: "approval";
  // The items the notice names (a liveness flag, a main escalation, or a stuck-work line): how a driver matches the notice to its items.
  items?: string[];
  // How it was sent. Absent on a record from before this field.
  route?: SendResult["route"];
  // Set only on a Watchdog send that exited 130: the exit code, and the one read-back at the saved destination ("off" when read-back is disabled). Absent on every other send.
  exitCode?: number;
  readback?: "confirmed" | "pending" | "incomplete" | "off";
}

const isIso = (v: unknown): v is string => typeof v === "string" && Number.isFinite(Date.parse(v));
function isoMap(v: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (k !== "" && isIso(x)) out[k] = x;
  return out;
}

function readAlerted(file: string): Alerted {
  const empty: Alerted = { sourceErrors: {}, crashes: {}, main: {}, liveness: {}, holdAnchor: {}, liveSince: {}, mainEscalated: {}, plane: {}, planeStale: "", wake: {}, link: {}, seen: {}, approval: {}, runs: {}, rows: {}, agentCheck: "", threads: {}, threadFailStreak: 0, orphans: {}, stewards: {}, failures: {}, quiet: {}, quietTries: {}, untold: { main: [], stuck: [], lostNotices: [] }, liveFalse: {} };
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return empty;
    const map = (v: unknown): Record<string, string> => {
      const out: Record<string, string> = {};
      if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
      return out;
    };
    const lines = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);
    const untold = { main: lines(raw.untold?.main), stuck: lines(raw.untold?.stuck), lostNotices: lines(raw.untold?.lostNotices) };
    return { ...raw, untold, sourceErrors: map(raw.sourceErrors), crashes: map(raw.crashes), main: map(raw.main), liveness: map(raw.liveness), holdAnchor: map(raw.holdAnchor), liveSince: map(raw.liveSince), mainEscalated: map(raw.mainEscalated), deliveries: Array.isArray(raw.deliveries) ? raw.deliveries : [], liveFalse: isoMap(raw.liveFalse), plane: map(raw.plane), planeStale: typeof raw.planeStale === "string" ? raw.planeStale : "", wake: map(raw.wake), link: map(raw.link), seen: map(raw.seen), approval: map(raw.approval), runs: map(raw.runs), rows: map(raw.rows), agentCheck: typeof raw.agentCheck === "string" ? raw.agentCheck : "", threads: map(raw.threads), threadFailStreak: Number.isInteger(raw.threadFailStreak) && raw.threadFailStreak >= 0 ? raw.threadFailStreak : 0, orphans: map(raw.orphans), stewards: map(raw.stewards), failures: map(raw.failures), quiet: quietMap(raw.quiet), quietTries: triesMap(raw.quietTries) };
  } catch {
    return empty; // no file yet, or a damaged one: nothing is remembered, so the worst case is one repeated alert
  }
}

// Temp file then rename. A failure to write is returned, not thrown: it costs a repeated alert, never a missed one.
function writeAlerted(file: string, alerted: Alerted): string {
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = `${file}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(alerted, null, 2) + "\n", "utf8");
    fs.renameSync(tmp, file);
    return "";
  } catch (err) {
    return String((err as Error).message ?? err).split("\n")[0];
  }
}

function takeUntold(alerted: Alerted, found: Candidates): void {
  const { main, stuck, lostNotices } = alerted.untold;
  found.mainAlerts += main.length;
  found.details.unshift(...main); // the first `mainAlerts` details are the faults on main
  noteStuck(found, ...stuck);
  noteNotReceived(found, lostNotices);
  found.carriedOver = stuck.length + lostNotices.length;
}

export function dropUntold(saved: Alerted, told: Partial<Untold>): void {
  for (const key of ["main", "stuck", "lostNotices"] as const) saved.untold[key] = saved.untold[key].filter((line) => !told[key]?.includes(line));
}
// The Coordinator has the line, so this gap is not told again. Set only by a send that worked: a failed one is tried again at the next scan.
export function markMergeGapTold(saved: Alerted, gap: MergeGap): void {
  saved.main.mergeGapTold = gap.lastMerge;
}
// Every line of a scan is in the Coordinator's message or on the owner's card.
export function noteTold(told: Untold): void {
  mutateDeliveries(commonPaths().alertedPath, (_, saved) => dropUntold(saved, told));
}

// The scan's last write. The send and read-back records live in the file, so what they wrote is kept. So are the lines that another scan added since this one started (`before`): nobody else holds them if that scan stopped. `unseen` are the notices this scan gave up on: they are settled together with the lines that now carry them.
function saveScan(file: string, alerted: Alerted, before: string, found: Candidates, unseen: string[]): string {
  const saved = readAlerted(file);
  alerted.deliveries = saved.deliveries;
  settle(alerted.deliveries ?? [], unseen, "readback-failed");
  alerted.untold = { main: found.details.slice(0, found.mainAlerts), stuck: [...found.stuck], lostNotices: [...found.lostNotices] };
  dropUntold(saved, (JSON.parse(before) as Alerted).untold); // `found` already has the lines this scan started with
  for (const key of ["main", "stuck", "lostNotices"] as const) alerted.untold[key].push(...saved.untold[key].filter((line) => !alerted.untold[key].includes(line)));
  return JSON.stringify(alerted) === before ? "" : writeAlerted(file, alerted);
}

// The last `bytes` of a JSONL file as parsed objects in file order. A cut first line and any line that is not JSON are skipped.
export function readJsonlRows(file: string, bytes = Infinity): Record<string, unknown>[] {
  const fd = fs.openSync(file, "r");
  try {
    const size = fs.fstatSync(fd).size;
    const start = Math.max(0, size - bytes);
    const buf = Buffer.alloc(size - start);
    fs.readSync(fd, buf, 0, buf.length, start);
    let text = buf.toString("utf8");
    if (start > 0) text = text.slice(text.indexOf("\n") + 1);
    const rows: Record<string, unknown>[] = [];
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      try {
        const row = JSON.parse(line);
        if (row && typeof row === "object" && !Array.isArray(row)) rows.push(row);
      } catch {
        // a half-written or foreign line
      }
    }
    return rows;
  } finally {
    fs.closeSync(fd);
  }
}

// Plane work-item sync. It reads `consecutive_failures` the sync itself keeps (`parts.<source>` of an `all` row, or the row of a manual single-source run), from the newest attempt of each source:
// dry runs, probes and `skipped-*` rows are not attempts. A source at 2 or more in a row counts once until it recovers. A log whose newest row is older than 6 hours counts once per outage.
// Only a host that runs the plane-sync timer (its own approval row) reads the log; a host the row leaves out has none to read.
function scanPlaneSync(file: string, now: number, alerted: Alerted, found: Candidates): void {
  if (!scheduleApprovalNow("plane-sync").ok || !fs.existsSync(file)) return;
  const rows = readJsonlRows(file, PLANE_SYNC_TAIL_BYTES);
  for (const source of PLANE_SYNC_SOURCES) {
    let entry: Record<string, unknown> | undefined;
    let ts = "";
    for (let i = rows.length - 1; i >= 0 && !entry; i--) {
      const row = rows[i];
      if (row.dry_run || row.probe) continue;
      const part = row.command === source ? row : row.command === "all" && row.parts && typeof row.parts === "object" ? (row.parts as Record<string, unknown>)[source] : undefined;
      if (!part || typeof part !== "object") continue;
      if (String((part as Record<string, unknown>).outcome ?? "").startsWith("skipped-")) continue;
      entry = part as Record<string, unknown>;
      ts = String(row.ts ?? "");
    }
    const streak = entry && typeof entry.consecutive_failures === "number" ? entry.consecutive_failures : 0;
    if (streak < PLANE_SYNC_FAILURE_STREAK) {
      delete alerted.plane[source];
      continue;
    }
    if (alerted.plane[source] !== undefined) continue;
    alerted.plane[source] = ts || "unknown";
    found.planeSyncFailures += 1;
    noteStuck(found, `plane-sync ${source} failed ${streak} times in a row (outcome ${String(entry?.outcome ?? "?")}, error ${String(entry?.error_class ?? "?")}, last ${ts || "?"})`);
  }
  let newest = "";
  for (let i = rows.length - 1; i >= 0 && !newest; i--) if (typeof rows[i].ts === "string" && !Number.isNaN(Date.parse(rows[i].ts as string))) newest = rows[i].ts as string;
  if (newest && now - Date.parse(newest) > PLANE_SYNC_STALE_MS) {
    if (alerted.planeStale !== newest) {
      alerted.planeStale = newest;
      found.planeSyncStale += 1;
      noteStuck(found, `plane-sync log is stale: newest row ${newest} (more than 6 hours ago; is plane-sync.timer running?)`);
    }
  } else {
    alerted.planeStale = "";
  }
}

// Every T3 environment link the local T3 holds, read from `t3 environment list --json`, with no config in between: a link within 5 days of `expiresAt` (or past it) counts once per (environment, expiresAt).
// This is the independent check beside t3-link-renew: a link the renewal's config leaves out, or a renewal that quietly fails, still shows here. Runs on every host that runs the watchdog.
async function scanLinkExpiry(p: ReturnType<typeof watchdogPaths>, now: number, alerted: Alerted, found: Candidates): Promise<void> {
  const text = p.t3EnvListFile ? fs.readFileSync(p.t3EnvListFile, "utf8") : await runText(p.t3Bin, ["environment", "list", "--json"], { timeout: 15_000 });
  const rows = JSON.parse(text);
  if (!Array.isArray(rows)) throw new Error("`t3 environment list --json` did not return an array");
  const live: Record<string, string> = {};
  for (const row of rows) {
    if (!row || typeof row !== "object" || typeof row.environmentId !== "string" || typeof row.expiresAt !== "string") continue;
    const at = Date.parse(row.expiresAt);
    if (Number.isNaN(at) || at - now >= LINK_EXPIRY_ALERT_MS) continue;
    live[row.environmentId] = row.expiresAt;
    if (alerted.link[row.environmentId] === row.expiresAt) continue;
    alerted.link[row.environmentId] = row.expiresAt;
    found.linksExpiring += 1;
    const days = ((at - now) / 86_400_000).toFixed(1);
    noteStuck(found, `T3 link "${String(row.label ?? row.environmentId)}" (${row.environmentId}) expires ${row.expiresAt} (${days} days left)`);
  }
  for (const env of Object.keys(alerted.link)) if (live[env] !== alerted.link[env]) delete alerted.link[env];
}

// Read the approved cadence even if a workflow has gone missing entirely.
export function wakePeriods(raw: string) {
  const periods = new Map<string, { everyMs?: number; dailyMs: number }>();
  for (const entry of raw.split(/^  (?=[\w-]+:\s*$)/m)) {
    const name = /^([\w-]+):/.exec(entry)?.[1];
    if (!name || name === "watchdog-hourly" || !/^    kind: t3-workflow\s*$/m.test(entry)) continue;
    const interval = /^    schedule:\s*["']?every (\d+) (minutes|hours)\b/m.exec(entry);
    const everyMs = interval ? Number(interval[1]) * (interval[2] === "hours" ? 3_600_000 : 60_000) : undefined;
    periods.set(name, { everyMs, dailyMs: DAY_MS });
  }
  return periods;
}

// "Any missed steward wake". Every schedule this host has approved and enabled (the approvals file says how often each fires) must have a workflows.jsonl row newer than its period plus slack
// (a daily one: 26 hours; an `every` one: 1.5 periods). A weekday- or interval-gated steward logs a skip row every day, so its period is one day. A workflow with no row at all gets the same grace from
// the first scan that saw it approved. A miss counts once per last row (so one miss is one alert) and clears when the workflow is on time again.
function scanMissedWakes(now: number, alerted: Alerted, found: Candidates): void {
  let raw: string;
  try {
    raw = fs.readFileSync(approvalsPath(), "utf8");
  } catch {
    return; // no approvals file: nothing is approved here
  }
  const host = stewardHostname();
  const entries = [...raw.matchAll(/^  ([A-Za-z0-9_-]+):\s*$/gm)].map((m) => m[1]);
  const periods = wakePeriods(raw);
  const names = entries.filter((n) => periods.has(n) && scheduleApproval(raw, n, host).ok);
  // An entry that is enabled on this host but lacks approved_by/approved_at is refused by every reader (workflow, plane-sync, qmd-refresh), so it would drop out of `names` without a word:
  // it is alerted here, once, and the alert clears when the entry is completed (or switched off).
  scanIncompleteApprovals(raw, host, entries, alerted, found);
  const last: Record<string, number> = {};
  if (fs.existsSync(LOG_PATH)) {
    for (const line of readLines(LOG_PATH)) {
      try {
        const row = JSON.parse(line);
        const at = rowTime(row);
        if (row && typeof row.workflow === "string" && !isByWatchdog(row) && !Number.isNaN(at) && at > (last[row.workflow] ?? 0)) last[row.workflow] = at;
      } catch {
        // not a row
      }
    }
  }
  for (const name of Object.keys(alerted.seen)) if (!names.includes(name)) delete alerted.seen[name];
  for (const name of names) {
    const period = periods.get(name)!;
    const limit = period.everyMs ? Math.round(period.everyMs * 1.5) : period.dailyMs + DAILY_SLACK_MS;
    const lastAt = last[name];
    if (lastAt === undefined) alerted.seen[name] ??= new Date(now).toISOString();
    const since = lastAt ?? Date.parse(alerted.seen[name]);
    if (now - since <= limit) {
      delete alerted.wake[name];
      if (lastAt !== undefined) delete alerted.seen[name];
      continue;
    }
    const key = lastAt === undefined ? "never" : new Date(lastAt).toISOString();
    if (alerted.wake[name] === key) continue;
    alerted.wake[name] = key;
    found.missedWakes += 1;
    noteStuck(found, `missed wake: ${name} has not logged since ${lastAt === undefined ? "the watchdog first saw it (no row yet)" : key} (expected every ${period.everyMs ? Math.round(period.everyMs / 60_000) + " minutes" : "day"})`);
  }
}

function scanIncompleteApprovals(raw: string, host: string, entries: string[], alerted: Alerted, found: Candidates): void {
  const incomplete = entries.filter((n) => scheduleApproval(raw, n, host).reason === "approval-incomplete");
  for (const name of Object.keys(alerted.approval)) if (!incomplete.includes(name)) delete alerted.approval[name];
  for (const name of incomplete) {
    if (alerted.approval[name] !== undefined) continue;
    alerted.approval[name] = "incomplete";
    found.incompleteApprovals += 1;
    noteStuck(found, `approval incomplete: ${name} is enabled on ${host} but has no approved_by or approved_at (YYYY-MM-DD) in schedule-approvals.yaml, so it will not run`);
  }
}

// The watchdog's own entry is the one nobody else watches: when it is enabled on this host but incomplete, the watchdog does not run its scans, but it still says so, once (the same alert, the same dedupe).
// It reads and alerts only: nothing else it would do runs.
// Its notice is read back like any other, or a watchdog that stopped could go unseen.
async function scanOwnIncompleteApproval(): Promise<Candidates> {
  const found = emptyCandidates();
  const file = commonPaths().alertedPath;
  const alerted = readAlerted(file);
  const before = JSON.stringify(alerted);
  takeUntold(alerted, found);
  try {
    const raw = fs.readFileSync(approvalsPath(), "utf8");
    const entries = [...raw.matchAll(/^  ([A-Za-z0-9_-]+):\s*$/gm)].map((m) => m[1]);
    scanIncompleteApprovals(raw, stewardHostname(), entries, alerted, found);
  } catch {
    // no readable approvals file: nothing to alert about
  }
  const unseen: string[] = [];
  if (!watchdogCheckOff("STEWARD_WATCHDOG_READBACK")) {
    const own = (alerted.deliveries ?? []).filter((d) => d.subject === "approval");
    await readbackPass(found, own, undefined, unseen).catch((err) => {
      appendWorkflowLog("watchdog-hourly", "error", `read-back: ${String((err as Error).message ?? err).split("\n")[0]}`, { action: "watchdog-readback" });
    });
  }
  const problem = saveScan(file, alerted, before, found, unseen);
  if (problem) found.details.push(`could not save ${path.basename(file)} (alerts may repeat): ${problem}`);
  return found;
}

// ---- T3's own state and the Kubernetes stewards: two more model-free checks ----
// Each is on by default and switched off by `STEWARD_WATCHDOG_THREADS=0` or `STEWARD_WATCHDOG_K8S=0`, read at every scan from the process env and from ~/.config/agent-harness/watchdog.env (either one at 0 turns the check off;
// editing that file is the way back, with no T3 restart, which would interrupt every running thread). `WATCHDOG_STALL_MINUTES` (env or the same file) changes the 30 minutes a thread may stay silent.

const watchdogSetting = (name: string): string => (process.env[name] ?? "").trim() !== "" ? String(process.env[name]).trim() : (watchdogEnvFile()[name] ?? "");
// Clock seam for the scan (WATCHDOG_NOW, epoch milliseconds, read at every scan). Unset or not a number means real time.
function watchdogNow(): number {
  const raw = watchdogSetting("WATCHDOG_NOW");
  const n = Number(raw);
  return raw !== "" && Number.isFinite(n) ? n : Date.now();
}
// A whole-number setting from the env or watchdog.env, read at every scan. Unset, empty, not a whole number or out of range (`min` is at least 1) falls back to the default.
function watchdogInt(name: string, dflt: number, min: number, max: number): number {
  const raw = watchdogSetting(name);
  if (raw === "") return dflt;
  const n = Number(raw);
  return Number.isInteger(n) && n >= min && n <= max ? n : dflt;
}
function stallMinutes(): number {
  return watchdogInt("WATCHDOG_STALL_MINUTES", 30, 1, 10_080);
}

function findOnPath(name: string): string {
  if (name.includes("/")) return fs.existsSync(name) ? name : "";
  for (const dir of checkPath().split(":")) {
    try {
      fs.accessSync(path.join(dir, name), fs.constants.X_OK);
      return path.join(dir, name);
    } catch {
      // not in this folder
    }
  }
  return "";
}

// Raises each fault in `current` that was not alerted before and clears each key that is gone. Call it only after a good read: a failed read must not clear anything (a flapping read would alert again).
export function raiseFaults(map: Record<string, string>, current: Map<string, string>, onFresh?: (key: string) => void): string[] {
  for (const key of Object.keys(map)) if (!current.has(key)) delete map[key];
  const fresh: string[] = [];
  for (const [key, detail] of current) {
    if (map[key] !== undefined) continue;
    map[key] = detail;
    onFresh?.(key);
    fresh.push(detail);
  }
  return fresh;
}

// The queries read T3's own database read-only (never written). An open run is one with no `completed_at` and a status that is not final; an open ask is a pending runtime request.
// They are the scout's queries, validated against this host's real state: a thread waiting on a live child run, or on a running subagent with no child thread that was touched inside the window, is not stalled;
// a thread blocked on a live thread wait (an open link request, or a command or tool call T3 touched inside the window) is not stalled; a hung call that T3 keeps touching counts as live (a known gap, shown by age in the scan row);
// only a subagent that is still "running" counts as an orphan (the 151 "idle" ones are old debris, and a parent with no open run would otherwise flag provider_native children that finished quietly);
// a running subagent whose child thread has no open run is stale, not an orphan: a lead that reuses one builder thread leaves the row "running" for ever. Stale rows are counted in the scan line and never alert.
// Rule C scans the whole subagents table (no index on status): about 4 seconds on this host's 18 GB database.
const OPEN_RUN_SQL = "r.completed_at IS NULL AND r.status IN ('queued','preparing','starting','running','waiting')";
const quietSince = (mins: number) => `strftime('%Y-%m-%dT%H:%M:%fZ','now','-${mins} minutes')`;
const ageMin = (col: string) => `CAST((julianday('now') - julianday(replace(substr(${col},1,23),'T',' '))) * 1440 AS INTEGER)`;
const STALLED_THREADS_SQL = (mins: number) => `SELECT r.run_id, t.thread_id, substr(t.title,1,60) AS title, r.status AS run_status, ${ageMin("t.updated_at")} AS age_min
FROM orchestration_v2_projection_runs r
JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
WHERE ${OPEN_RUN_SQL}
  AND t.thread_id NOT LIKE 'workflow:%'
  AND t.archived_at IS NULL AND t.deleted_at IS NULL
  AND t.updated_at < ${quietSince(mins)}
  AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_runtime_requests q WHERE q.thread_id = t.thread_id AND q.status = 'pending')
  AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items i WHERE i.thread_id = t.thread_id AND i.type = 'link_request' AND i.status = 'waiting')
  AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items i WHERE i.thread_id = t.thread_id AND i.type IN ('command_execution','dynamic_tool') AND i.status IN ('pending','running','waiting') AND i.updated_at >= ${quietSince(mins)})
  AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_subagents s
                  LEFT JOIN orchestration_v2_projection_runs cr ON cr.thread_id = s.child_thread_id AND cr.completed_at IS NULL AND cr.status IN ('queued','preparing','starting','running','waiting')
                  WHERE s.thread_id = t.thread_id AND s.status = 'running'
                    AND (cr.run_id IS NOT NULL OR (s.child_thread_id IS NULL AND s.updated_at >= ${quietSince(mins)})))
ORDER BY t.updated_at;`;
// An orphan's age and quiet cutoff run from the later of the subagent row's update and its child thread's update: the subagent row does not move while the child works.
// With no child thread row, the subagent row's own time stands.
const ORPHAN_LAST_TOUCH = "MAX(s.updated_at, COALESCE(ct.updated_at, s.updated_at))";
const ORPHAN_SUBAGENTS_SQL = (mins: number) => `SELECT s.subagent_id, s.origin, s.thread_id AS parent_thread_id, s.child_thread_id, ${ageMin(ORPHAN_LAST_TOUCH)} AS age_min,
  CASE WHEN s.child_thread_id IS NULL OR EXISTS (SELECT 1 FROM orchestration_v2_projection_runs cr WHERE cr.thread_id = s.child_thread_id AND cr.completed_at IS NULL AND cr.status IN ('queued','preparing','starting','running','waiting')) THEN 1 ELSE 0 END AS child_open
FROM orchestration_v2_projection_subagents s
LEFT JOIN orchestration_v2_projection_threads ct ON ct.thread_id = s.child_thread_id
WHERE s.status = 'running'
  AND s.thread_id NOT LIKE 'workflow:%'
  AND ${ORPHAN_LAST_TOUCH} < ${quietSince(mins)}
  AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.thread_id = s.thread_id AND ${OPEN_RUN_SQL})
ORDER BY ${ORPHAN_LAST_TOUCH};`;
const ACTIVE_THREADS_SQL = `SELECT COUNT(*) AS active, COALESCE(MAX(${ageMin("t.updated_at")}), 0) AS oldest_min
FROM orchestration_v2_projection_runs r
JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
WHERE ${OPEN_RUN_SQL} AND t.thread_id NOT LIKE 'workflow:%' AND t.archived_at IS NULL AND t.deleted_at IS NULL;`;
const SQLITE_TIMEOUT_MS = 30_000;
// Test-only override: WATCHDOG_SQLITE_TIMEOUT_MS (whole ms, 50 to 300000) lets a test see a timeout without waiting 30 s. Anything else means the default.
function sqliteTimeoutMs(): number {
  const n = Number(process.env.WATCHDOG_SQLITE_TIMEOUT_MS ?? "");
  return Number.isInteger(n) && n >= 50 && n <= 300_000 ? n : SQLITE_TIMEOUT_MS;
}

async function sqliteRows(bin: string, db: string, sql: string): Promise<Record<string, unknown>[]> {
  const timeoutMs = sqliteTimeoutMs();
  const r = await runCommandResult(bin, ["-readonly", "-json", db], { timeout: timeoutMs, input: `.timeout 3000\n${sql}\n`, env: { ...process.env, PATH: checkPath() } });
  if (r.timedOut) throw new Error(`sqlite3 timed out after ${timeoutMs / 1000} s`);
  if (r.code !== 0) throw new Error(`sqlite3 exited ${r.code}: ${lastLineOf(r.stderr).slice(0, 120)}`);
  const text = r.stdout.trim();
  if (!text) return []; // sqlite3 prints nothing, not `[]`, when a query returns no rows
  const rows = JSON.parse(text);
  if (!Array.isArray(rows)) throw new Error("sqlite3 did not return a JSON array");
  return rows as Record<string, unknown>[];
}

// The later check of a relay notice (ask-owner.ts) whose reply had not come when the 180 s wait ran out: its `relay-queued-timeout` row is open until a settling row carries the same nonce.
// It only reads. The relay thread is local, and T3 keeps the reply on the run that made it.
const RELAY_REPLY_WAIT_MS = 30 * 60_000;
// A read that fails says nothing about the notice, so it is logged as `relay-read-error`, the notice stays open and the next scan reads again, however many failed. The 12th failed read of a notice (about two hours of
// scans, the time after which an unresolved flag is escalated too, MAIN_ESCALATE_MS) is reported as a fault of the watchdog itself. The scan row then names the open notices in `relayUnreadable`.
// Once a scan sees a saved report, it skips another alert while any notice in that report is still open. Overlapping scans can both report before either sees the other's row.
const RELAY_READ_TRIES = 12;
// Every row the later check writes carries this field. The row has today's time and the name of the workflow that sent the notice, but that workflow did not run or end now: a reader that takes a row for a sign of life
// skips it (scanMissedWakes, and `open-items --baseline`).
const BY_WATCHDOG = { loggedBy: "watchdog" };
const isByWatchdog = (row: Record<string, unknown>): boolean => row.loggedBy === BY_WATCHDOG.loggedBy;

interface QueuedRelays {
  /** The open notices by nonce, each with its failed reads so far. */
  open: Map<string, { row: Record<string, unknown>; failedReads: number }>;
  /** The notices named by the scan rows that reported the read fault, open or not. */
  named: Set<string>;
}

/** What the log's rows say about the queued notices. Only a row of the later check settles one. */
export function foldQueuedRelays(rows: Record<string, unknown>[]): QueuedRelays {
  const open: QueuedRelays["open"] = new Map();
  const named = new Set<string>();
  for (const row of rows) {
    if (row.action === "watchdog-scan" && Array.isArray(row.relayUnreadable)) for (const nonce of row.relayUnreadable) named.add(nonce);
    if (row.stage !== "ask-owner" || typeof row.nonce !== "string") continue;
    const known = open.get(row.nonce);
    if (row.outcome === "relay-queued-timeout") open.set(row.nonce, { row, failedReads: 0 });
    else if (!isByWatchdog(row)) continue;
    else if (row.outcome !== "relay-read-error") open.delete(row.nonce);
    else if (known) known.failedReads += 1;
  }
  return { open, named };
}

/** Whether to report that the replies cannot be read. A named notice that is settled means nothing, so it does not matter whether a report lands before or after the settlement. */
export function relayFaultDue({ open, named }: QueuedRelays): boolean {
  const notices = [...open];
  return notices.some(([, o]) => o.failedReads >= RELAY_READ_TRIES) && !notices.some(([nonce]) => named.has(nonce));
}

/** What one read says about an open notice. A failed read never makes it failed. */
export function queuedRelayVerdict(read: RelayRead, waitMs: number): { state: "relayed" | "failed" | "read-error" | "open"; detail: string } {
  if (read.readError !== undefined) return { state: "read-error", detail: `the relay's reply could not be read: ${read.readError}` };
  if (read.reply) {
    const problem = relayReplyProblem(read.reply);
    return { state: problem ? "failed" : "relayed", detail: problem };
  }
  return waitMs < RELAY_REPLY_WAIT_MS ? { state: "open", detail: "" } : { state: "failed", detail: `no relay reply within ${RELAY_REPLY_WAIT_MS / 60_000} minutes` };
}

/**
 * Settles the open notices: `relayed` writes the row a prompt reply would have led to (`run-end-notified` for a run end, `relay-confirmed` for an ask, which already has its `ask-notified` row), an error or no reply in time `notify-failed`.
 * Returns the read fault to report, if one is due: its reason and the open notices. When the watchdog stops before the scan row is written, the next scan reports only if the reads still fail then.
 */
export function settleQueuedRelays(now: number, dbPath: string, sqliteBin: string): Promise<{ reason: string; open: string[] } | undefined> {
  const lookAtLog = () => foldQueuedRelays(fs.existsSync(LOG_PATH) ? readJsonlRows(LOG_PATH) : []);
  return (async () => {
    let unreadable = "";
    for (const [nonce, { row }] of lookAtLog().open) {
      const read: RelayRead = await sqliteRows(sqliteBin, dbPath, relayReplySql(String(row.relayThreadId), nonce)).then(
        ([reply]) => ({ reply }),
        (err) => ({ readError: String((err as Error).message ?? err).split("\n")[0] }),
      );
      // Another scan can have settled it during the read. All scans run on T3's one event loop, so with no await from this look to the append below, only one of them writes.
      if (!lookAtLog().open.has(nonce)) continue;
      const waitMs = now - Date.parse(String(row.sentAt));
      const { state, detail } = queuedRelayVerdict(read, waitMs);
      if (state === "open") continue;
      if (read.readError !== undefined) unreadable = read.readError;
      const { workflow, run, stage, route, runOutcome } = row;
      const settledAs = state === "read-error" ? "relay-read-error" : state === "failed" ? "notify-failed" : runOutcome === undefined ? "relay-confirmed" : "run-end-notified";
      appendWorkflowRow({ workflow, run, stage, outcome: settledAs, ...(runOutcome === undefined ? { ["ask"]: row["ask"] } : { runOutcome }), route, nonce, waitMs, ...BY_WATCHDOG, ...(detail ? { detail: detail.slice(0, 300) } : {}) });
    }
    const queued = lookAtLog();
    return unreadable && relayFaultDue(queued) ? { reason: unreadable, open: [...queued.open.keys()] } : undefined;
  })();
}

// Check (a): stalled non-workflow threads and orphaned subagents. Returns the line the scan row carries. A missing sqlite3 or database, or a query that fails, is a failed read, never a stalled thread.
// The first failed read in a row is only shown on the scan row (a timeout under load is common). The second in a row is one deduped alert (key `unavailable`, counted in threadCheckFailures)
// that clears after a good read.
const THREAD_FAIL_STREAK = 2;
async function scanThreads(dbPath: string, sqliteBin: string, alerted: Alerted, found: Candidates, held = new Set<string>()): Promise<string> {
  const mins = stallMinutes();
  const unavailable = (why: string): string => {
    const streak = alerted.threadFailStreak + 1;
    alerted.threadFailStreak = streak;
    found.threadCheckStreak = streak;
    if (streak < THREAD_FAIL_STREAK) return `unavailable (1st failure, no alert yet): ${why}`;
    const detail = `T3 thread check failed: ${why}`;
    if (alerted.threads.unavailable === undefined) {
      alerted.threads.unavailable = detail;
      found.threadCheckFailures += 1;
      noteStuck(found, detail);
    }
    return `unavailable: ${why}`;
  };
  const bin = findOnPath(sqliteBin);
  if (!bin) return unavailable("no sqlite3");
  if (!fs.existsSync(dbPath)) return unavailable(`no database at ${dbPath}`);
  try {
    const stalled = (await sqliteRows(bin, dbPath, STALLED_THREADS_SQL(mins))).filter(r => !held.has(String(r.thread_id)));
    const orphanRows = await sqliteRows(bin, dbPath, ORPHAN_SUBAGENTS_SQL(mins));
    const orphans = orphanRows.filter((r) => Number(r.child_open) === 1);
    const stale = orphanRows.filter((r) => Number(r.child_open) !== 1);
    const active = (await sqliteRows(bin, dbPath, ACTIVE_THREADS_SQL))[0] ?? {};
    const stalledNow = new Map<string, string>(stalled.map((r) => [`${r.thread_id}|${r.run_id}`, `stalled thread ${String(r.thread_id)} "${String(r.title ?? "")}": run ${r.run_status} with no update for ${r.age_min} min, no ask and no live child`]));
    const orphansNow = new Map<string, string>(orphans.map((r) => [String(r.subagent_id), `orphaned subagent ${String(r.subagent_id)} (${r.origin}) still running ${r.age_min} min after its last update; parent thread ${String(r.parent_thread_id)} has no open run`]));
    const stalledFresh = raiseFaults(alerted.threads, stalledNow, (key) => {
      (found.failureIds ??= []).push(failureDigest(`thread|${key}`));
    }); // `unavailable` is not in `stalledNow`, so a good read re-arms it
    const orphanFresh = raiseFaults(alerted.orphans, orphansNow);
    alerted.threadFailStreak = 0; found.threadCheckStreak = 0; // every query above succeeded: a good read ends the streak
    found.stalledThreads += stalledFresh.length;
    found.orphanSubagents += orphanFresh.length;
    noteStuck(found, ...stalledFresh, ...orphanFresh);
    return `ok: ${Number(active.active ?? 0)} active non-workflow runs, oldest silent ${Number(active.oldest_min ?? 0)} min; ${stalled.length} stalled, ${orphans.length} orphaned, ${stale.length} stale (child idle) (limit ${mins} min)`;
  } catch (err) {
    return unavailable(String((err as Error).message ?? err).split("\n")[0].slice(0, 160));
  }
}

// Check (b): the Kubernetes Discord stewards listed in agents.json, read with the view-only kubeconfig. The kubeconfig is fetched at tick time into a 0600 file in a private folder, deleted afterwards, and never logged
// (a failure is logged by its exit code only). Where kubectl or op is absent the check is skipped quietly: the op shim that stands in on a host without 1Password exits 127, which also counts as absent.
const KUBECONFIG_REF = "op://developer/homelab-bot/kubeconfig";
const K8S_TIMEOUT_MS = 30_000;

async function scanStewards(opBin: string, kubectlBin: string, registerPath: string, alerted: Alerted, found: Candidates, now: number): Promise<string> {
  const kubectl = findOnPath(kubectlBin);
  const op = findOnPath(opBin);
  if (!kubectl || !op) return `skipped: no ${!kubectl ? "kubectl" : "op"} on this host`;
  const env = { ...process.env, PATH: checkPath() };
  const cluster = (why: string, lines: string[]): string => {
    const detail = `cannot read the Kubernetes stewards: ${why}`;
    if (alerted.stewards.cluster === undefined) {
      alerted.stewards.cluster = detail;
      found.stewardFaults += 1;
      noteStuck(found, detail);
    }
    return `unreadable: ${why}; ${lines.join("; ")}`;
  };
  let specs: K8sStewardSpec[];
  try {
    specs = loadK8sStewards(registerPath);
  } catch (err) {
    return cluster(String((err as Error).message ?? err).split("\n")[0].slice(0, 120), ["register=unreadable"]);
  }
  const unknownLines = specs.map((s) => `${s.name}=unknown`);
  let dir = "";
  try {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), "watchdog-kube-"));
    const file = path.join(dir, "kubeconfig");
    const got = await runCommandResult(op, ["read", KUBECONFIG_REF], { timeout: K8S_TIMEOUT_MS, env });
    if (got.code === 127) return "skipped: no op on this host"; // the shim that stands in for 1Password says it is not installed
    if (got.code !== 0 || !got.stdout.trim()) return cluster(`op read exited ${got.code}`, unknownLines);
    fs.writeFileSync(file, got.stdout, { mode: 0o600 });
    const states = await Promise.all(
      specs.map(async (spec): Promise<StewardState> => {
        const r = await runCommandResult(kubectl, ["--kubeconfig", file, "--request-timeout=20s", "-n", spec.namespace, "get", `${spec.kind},pods`, "-o", "json"], { timeout: K8S_TIMEOUT_MS, env });
        const unread = { line: `${spec.name}=unknown`, faults: new Map<string, string>(), rolling: false, unread: true };
        if (r.code !== 0) return unread;
        try {
          return stewardState(spec, JSON.parse(r.stdout), now);
        } catch {
          return unread;
        }
      }),
    );
    const lines = states.map((s) => s.line);
    const unreadNames = specs.filter((_, i) => states[i].unread).map((s) => s.name);
    // The faults of a steward that could not be read, or is mid-rollout, are left as they were: only a steward read cleanly can clear or raise its own.
    const current = new Map<string, string>();
    specs.forEach((spec, i) => {
      const settled = !states[i].unread && !states[i].rolling;
      if (settled) for (const [k, d] of states[i].faults) current.set(k, d);
      else for (const [k, d] of Object.entries(alerted.stewards)) if (k.startsWith(`${spec.name}|`)) current.set(k, d);
      if (states[i].rolling) for (const [k, d] of states[i].faults) if (k.endsWith("|restarts") || k.endsWith("|missing")) current.set(k, d);
    });
    if (unreadNames.length > 0) {
      if (alerted.stewards.cluster !== undefined) current.set("cluster", alerted.stewards.cluster);
      const fresh = raiseFaults(alerted.stewards, current);
      found.stewardFaults += fresh.length;
      noteStuck(found, ...fresh);
      return cluster(`kubectl failed for ${unreadNames.join(", ")}`, lines);
    }
    const fresh = raiseFaults(alerted.stewards, current); // `cluster` is not in `current`, so a good read clears it
    found.stewardFaults += fresh.length;
    noteStuck(found, ...fresh);
    return lines.join("; ");
  } catch (err) {
    return cluster(String((err as Error).message ?? err).split("\n")[0].slice(0, 120), unknownLines);
  } finally {
    if (dir) fs.rmSync(dir, { recursive: true, force: true });
  }
}

// ---- Quiet threads: a thread that ended its turn and has been quiet a while (the stalled-run check only sees open runs) ----
// The collector (collectQuiet) is SQL only, no model. The judge step (judgeQuiet) asks `agent-check quiet` about each thread that is new at its (message id, step) and sends one notice to the Coordinator for a `handoff`.
// On by default; `STEWARD_WATCHDOG_QUIET=0` (env or watchdog.env, read at every scan) turns it off. `WATCHDOG_QUIET_MINUTES` sets the first step (default 60, 30 or more; anything else falls back to 60); the later steps are
// fixed at 120, 240, 720 and 1440 minutes. (One number read by the same helper as WATCHDOG_STALL_MINUTES is simpler than a list setting.)
// Message text is read only by judgeQuiet and goes only to `agent-check quiet` on stdin: never to a log row, a step result or the notice.
interface QuietEntry { key: string; msgId: string; verdict: string }
interface QuietTries { key: string; msgId: string; n: number; attempts: number; retryAfter: number }
interface QuietItem { threadId: string; msgId: string; step: number; quietMinutes: number }
interface QuietLeft { threadId: string; msgId: string; reason: string }

function quietMap(v: unknown): Record<string, QuietEntry> {
  const out: Record<string, QuietEntry> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) {
    for (const [k, x] of Object.entries(v as Record<string, any>)) if (x && typeof x.key === "string" && typeof x.msgId === "string" && typeof x.verdict === "string") out[k] = { key: x.key, msgId: x.msgId, verdict: x.verdict };
  }
  return out;
}
function triesMap(v: unknown): Record<string, QuietTries> {
  const out: Record<string, QuietTries> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) {
    for (const [k, x] of Object.entries(v as Record<string, any>)) {
      if (x && typeof x.key === "string" && typeof x.msgId === "string" && Number.isFinite(x.n) && Number.isFinite(x.attempts) && Number.isFinite(x.retryAfter)) out[k] = { key: x.key, msgId: x.msgId, n: x.n, attempts: x.attempts, retryAfter: x.retryAfter };
    }
  }
  return out;
}

const QUIET_FIRST_DEFAULT = 60;
const QUIET_FIRST_MIN = 30;
const QUIET_LATER_STEPS = [120, 240, 720, 1440];
// A thread whose own judge call fails is tried again after 30, then 60, 120 and 240 minutes (then every 240). The delay is per thread and is kept across a step change while its message is unchanged, so a step boundary
// never causes a quick second try. One lone failing thread therefore writes at most 2 error rows in any 62 minutes. Fixed on purpose: a knob here could break that bound.
const QUIET_RETRY_MINUTES = [30, 60, 120, 240];
const QUIET_POISON_TRIES = 3;
const QUIET_BATCH_MAX = 20;
const QUIET_MESSAGES_READ = 50;
const QUIET_JUDGE_TIMEOUT_MS = 330_000;
const THREAD_ID_RE = /^[A-Za-z0-9:_.-]+$/;

const quietFirstMinutes = (): number => watchdogInt("WATCHDOG_QUIET_MINUTES", QUIET_FIRST_DEFAULT, QUIET_FIRST_MIN, 10_080);
const quietSteps = (first: number): number[] => [first, ...QUIET_LATER_STEPS.filter((s) => s > first)];
// The largest step the thread has reached; 0 when it is quieter than the first step.
const quietStepOf = (minutes: number, steps: number[]): number => steps.filter((s) => s <= minutes).pop() ?? 0;

const REAL_MESSAGE_SQL = (a: string) => `${a}.streaming = 0 AND json_type(${a}.payload_json,'$.notification') IS NULL AND json_type(${a}.payload_json,'$.delegatedCompletion') IS NULL AND COALESCE(json_extract(${a}.payload_json,'$.text'),'') <> ''`;
const NEWEST_REAL_MESSAGE_SQL = `(SELECT m2.rowid FROM orchestration_v2_projection_messages m2 WHERE m2.thread_id = t.thread_id AND ${REAL_MESSAGE_SQL("m2")} ORDER BY m2.created_at DESC, m2.message_id DESC LIMIT 1)`;
// The thread's facts as of its newest real message (not a notification, not a child's delegated result, not streaming, with text). An open PR is one whose snapshot says `open`: no snapshot, or a null state, is not open.
const quietSelect = (where: string) => `SELECT t.thread_id, substr(t.title,1,80) AS title, COALESCE(t.provider_instance_id,'') AS seat, m.message_id, m.role, m.created_at AS msg_at, COALESCE(json_extract(m.payload_json,'$.createdBy'),'') AS created_by,
  COALESCE((SELECT r.status FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC LIMIT 1),'') AS last_run,
  EXISTS(SELECT 1 FROM orchestration_v2_projection_runtime_requests q WHERE q.thread_id = t.thread_id AND q.status = 'pending') AS pending_ask,
  EXISTS(SELECT 1 FROM scheduled_tasks s WHERE s.thread_id = t.thread_id AND s.enabled = 1) AS scheduled,
  COALESCE((SELECT json_group_array(json_object('repo', json_extract(pr.value,'$.repository'), 'number', json_extract(pr.value,'$.number'), 'watched', json_type(pr.value,'$.watch') = 'object')) FROM json_each(t.payload_json,'$.pullRequests') pr WHERE json_extract(pr.value,'$.snapshot.state') = 'open'),'[]') AS open_prs
FROM orchestration_v2_projection_threads t
JOIN orchestration_v2_projection_messages m ON m.rowid = ${NEWEST_REAL_MESSAGE_SQL}
WHERE ${where}`;
// `nowIso` and `cutoffIso` are passed in, never read from SQLite's own clock, so a test drives every tick from one virtual clock.
const QUIET_THREADS_SQL = (nowIso: string, cutoffIso: string) => `${quietSelect(`t.archived_at IS NULL AND t.deleted_at IS NULL AND t.thread_id NOT LIKE 'workflow:%'
  AND json_extract(t.payload_json,'$.settledAt') IS NULL
  AND json_extract(t.payload_json,'$.pinnedAt') IS NULL
  AND (json_extract(t.payload_json,'$.snoozedUntil') IS NULL OR json_extract(t.payload_json,'$.snoozedUntil') <= ${sqlQuote(nowIso)})
  AND json_extract(t.payload_json,'$.lineage.relationshipToParent') IS NULL
  AND json_type(t.payload_json,'$.delegatedFrom') IS NULL
  AND json_extract(t.payload_json,'$.lineage.sideChat') IS NOT 1
  AND json_extract(t.payload_json,'$.lineage.workflowStep') IS NOT 1
  AND json_extract(t.payload_json,'$.handoff.state') IS NOT 'departed'
  AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND ${OPEN_RUN_SQL})
  AND m.created_at <= ${sqlQuote(cutoffIso)}`)}
ORDER BY m.created_at ASC;`;

function quietAuthor(role: unknown, createdBy: unknown): "agent" | "owner" | "other-agent" | "unknown" {
  if (role === "assistant") return "agent";
  if (role === "user") return createdBy === "agent" ? "other-agent" : createdBy === "user" ? "owner" : "unknown";
  return "unknown";
}

// Why a reported (`handoff`) thread is no longer on the list, for the false-notice measure. First match wins: a new message, then a run that started, then settled, then archived or deleted.
async function quietLeftReasons(bin: string, db: string, gone: { threadId: string; msgId: string }[]): Promise<QuietLeft[]> {
  const valid = gone.filter((g) => THREAD_ID_RE.test(g.threadId));
  let facts = new Map<string, Record<string, unknown>>();
  if (valid.length > 0) {
    try {
      const rows = await sqliteRows(bin, db, `SELECT t.thread_id, t.archived_at, t.deleted_at, json_extract(t.payload_json,'$.settledAt') AS settled,
  (SELECT m2.message_id FROM orchestration_v2_projection_messages m2 WHERE m2.thread_id = t.thread_id AND ${REAL_MESSAGE_SQL("m2")} ORDER BY m2.created_at DESC, m2.message_id DESC LIMIT 1) AS newest,
  EXISTS(SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND ${OPEN_RUN_SQL}) AS open_run
FROM orchestration_v2_projection_threads t WHERE t.thread_id IN (${valid.map((g) => sqlQuote(g.threadId)).join(",")});`);
      facts = new Map(rows.map((r) => [String(r.thread_id), r]));
    } catch {
      // the reason falls back to "other"
    }
  }
  return gone.map((g) => {
    const f = facts.get(g.threadId);
    let reason = "other";
    if (f) {
      if (f.newest !== null && f.newest !== undefined && String(f.newest) !== g.msgId) reason = "new-message";
      else if (Number(f.open_run) === 1) reason = "run-started";
      else if (f.settled !== null && f.settled !== undefined) reason = "settled";
      else if (f.archived_at || f.deleted_at) reason = "archived";
    }
    return { threadId: g.threadId, msgId: g.msgId, reason };
  });
}

// Threads waiting on the owner: a quiet thread that an open owner question in the coordinator ledger points at is waiting on the owner, not on another agent, so the quiet check leaves it out.
const LEDGER_TIMEOUT_MS = 15_000;
const stripT3Prefix = (v: unknown): string => (typeof v === "string" ? v.trim().replace(/^t3:/, "") : "");

// The thread refs (the t3: prefix stripped) that the open rows point at: each open row's worker, and the pane or conversation of a ledger workstream that an open row names by its worker or workstream.
function openOwnerWaitRefs(asks: unknown[], workstreams: unknown[]): Set<string> {
  const refs = new Set<string>();
  const askNames = new Set<string>();
  for (const row of asks) {
    if (typeof row !== "object" || row === null) continue;
    const r = row as Record<string, unknown>;
    if (typeof r.state === "string" && r.state !== "open") continue;
    const worker = stripT3Prefix(r.worker);
    if (worker) refs.add(worker);
    for (const name of [r.worker, r.workstream]) if (typeof name === "string" && name.trim()) askNames.add(name.trim());
  }
  for (const ws of workstreams) {
    if (typeof ws !== "object" || ws === null) continue;
    const w = ws as Record<string, unknown>;
    if (typeof w.name !== "string" || !askNames.has(w.name.trim())) continue;
    for (const v of [w.pane, w.conversation]) {
      const ref = stripT3Prefix(v);
      if (ref) refs.add(ref);
    }
  }
  return refs;
}

// A thread id matches a ref exactly (`<T>`, `t3:<T>`), or as the last segment after a colon (`t3:mcp:<T>`), so a short id never matches inside a longer one.
function matchesOwnerWaitRef(threadId: string, openRefs: Set<string>): boolean {
  const norm = stripT3Prefix(threadId);
  if (!norm) return false;
  for (const ref of openRefs) if (ref === norm || ref.endsWith(":" + norm)) return true;
  return false;
}

// Both liveness and quiet-thread selection use one snapshot per scan.
// A failed ledger read suppresses no quiet thread.
type OwnerWaits = { refs: Set<string>; failed: boolean };
async function ledgerOpenOwnerRefs(ledgerBin: string, source?: Awaited<ReturnType<typeof ledgerWorkstreamsSource>>): Promise<OwnerWaits> {
  const workstreams = source ?? await ledgerWorkstreamsSource(ledgerBin);
  const bin = findOnPath(ledgerBin);
  if (!bin || !workstreams.rows) return { refs: new Set(), failed: workstreams.status === "error" };
  const opts = { timeout: LEDGER_TIMEOUT_MS, env: { ...process.env, PATH: checkPath() } };
  const asks = await runCommandResult(bin, ["list", "asks", "--state", "open", "--json"], opts);
  if (!asks.timedOut && asks.code === 0) {
    try {
      const rows = JSON.parse(asks.stdout);
      if (Array.isArray(rows)) return { refs: openOwnerWaitRefs(rows, workstreams.rows), failed: false };
    } catch { /* The caller reports a failed ledger read. */ }
  }
  return { refs: new Set(), failed: true };
}

// The collector. Read-only against the database; it changes only the in-memory `alerted` it is given (the caller saves it). Off, or a failed query, changes nothing.
// Order, fixed: select, compute each thread's step, forget the entries whose thread left or has a new message, drop the threads waiting on the owner (open asks in the ledger), drop the ones already judged at this key, drop the ones waiting to retry, sort longest-quiet first, then cap at 20 (so judged and failing threads never fill the slots).
async function collectQuiet(now: number, dbPath: string, sqliteBin: string, ledgerBin: string, alerted: Alerted, found: Candidates, ownerWaits?: OwnerWaits, held = new Set<string>()): Promise<void> {
  if (watchdogCheckOff("STEWARD_WATCHDOG_QUIET")) {
    found.quietInfo = "off";
    return;
  }
  const first = quietFirstMinutes();
  const steps = quietSteps(first);
  const bin = findOnPath(sqliteBin);
  if (!bin || !fs.existsSync(dbPath)) {
    found.quietInfo = "failed: no sqlite3 or no database";
    return;
  }
  let rows: Record<string, unknown>[];
  try {
    rows = await sqliteRows(bin, dbPath, QUIET_THREADS_SQL(new Date(now).toISOString(), new Date(now - first * 60_000).toISOString()));
  } catch (err) {
    found.quietInfo = `failed: ${String((err as Error).message ?? err).split("\n")[0].slice(0, 160)}`;
    return;
  }
  const selected = new Map<string, QuietItem>();
  for (const r of rows) {
    const threadId = String(r.thread_id ?? "");
    const at = Date.parse(String(r.msg_at ?? ""));
    if (held.has(threadId) || !THREAD_ID_RE.test(threadId) || !Number.isFinite(at)) continue;
    const minutes = Math.floor((now - at) / 60_000);
    const step = quietStepOf(minutes, steps);
    if (step > 0) selected.set(threadId, { threadId, msgId: String(r.message_id ?? ""), step, quietMinutes: minutes });
  }
  // Entries whose thread left the list or has a new message are dropped; a dropped `handoff` is a `left` row (the others are dropped silently).
  const gone: { threadId: string; msgId: string }[] = [];
  const newMessage: QuietLeft[] = [];
  for (const [tid, entry] of Object.entries(alerted.quiet)) {
    const sel = selected.get(tid);
    if (sel && sel.msgId === entry.msgId) continue;
    delete alerted.quiet[tid];
    if (entry.verdict !== "handoff") continue;
    if (sel) newMessage.push({ threadId: tid, msgId: entry.msgId, reason: "new-message" });
    else gone.push({ threadId: tid, msgId: entry.msgId });
  }
  for (const [tid, tr] of Object.entries(alerted.quietTries)) {
    const sel = selected.get(tid);
    if (!sel || sel.msgId !== tr.msgId) delete alerted.quietTries[tid];
  }
  // Threads waiting on the owner leave the selection after the entries above are read, so an alerted thread keeps its key and is judged again once its open asks close. They are not remembered, so they are never noticed while waiting.
  let waitingOnOwner = 0;
  let ledgerFailed = false;
  if (selected.size > 0) {
    const ledger = ownerWaits ?? await ledgerOpenOwnerRefs(ledgerBin);
    ledgerFailed = ledger.failed;
    if (!ledger.failed && ledger.refs.size > 0) {
      for (const tid of [...selected.keys()]) {
        if (matchesOwnerWaitRef(tid, ledger.refs)) {
          selected.delete(tid);
          waitingOnOwner += 1;
        }
      }
    }
  }
  found.quietLeft = [...newMessage, ...(gone.length > 0 ? await quietLeftReasons(bin, dbPath, gone) : [])];
  const fresh = [...selected.values()].filter((i) => alerted.quiet[i.threadId]?.key !== `${i.msgId}|${i.step}`);
  const ready = fresh.filter((i) => (alerted.quietTries[i.threadId]?.retryAfter ?? 0) <= now);
  ready.sort((a, b) => b.quietMinutes - a.quietMinutes);
  found.quietItems = ready.slice(0, QUIET_BATCH_MAX);
  found.quietThreads = selected.size;
  found.quietToJudge = found.quietItems.length;
  const waiting = fresh.length - ready.length;
  found.quietInfo = `ok: ${selected.size} quiet, ${ready.length} new to judge (first step ${first} min)${ready.length > QUIET_BATCH_MAX ? `, judging ${QUIET_BATCH_MAX} of ${ready.length}` : ""}${waiting > 0 ? `, ${waiting} waiting to retry` : ""}${waitingOnOwner > 0 ? `, ${waitingOnOwner} waiting on owner (open ask)` : ""}${ledgerFailed ? ", ledger failed" : ""}`;
}

// A thread whose own call failed. `counted` is false in a systemic failure (3 or more threads sent and none got a verdict: key, rate limit, outage), which is no thread's fault: no try is counted and the
// delay does not grow, so after an outage every thread is tried again within 30 minutes. Otherwise it counts one try; the third try on one key parks the key as `error` (logged, never sent).
function recordQuietFailure(alerted: Alerted, item: QuietItem, now: number, counted: boolean): void {
  const key = `${item.msgId}|${item.step}`;
  const prev = alerted.quietTries[item.threadId];
  const sameMessage = prev !== undefined && prev.msgId === item.msgId;
  let attempts = sameMessage ? prev.attempts : 0;
  let n = sameMessage && prev.key === key ? prev.n : 0;
  if (counted) {
    attempts += 1;
    n += 1;
  }
  const delay = QUIET_RETRY_MINUTES[Math.min(Math.max(attempts, 1) - 1, QUIET_RETRY_MINUTES.length - 1)];
  alerted.quietTries[item.threadId] = { key, msgId: item.msgId, n, attempts, retryAfter: now + delay * 60_000 };
  if (n >= QUIET_POISON_TRIES) alerted.quiet[item.threadId] = { key, msgId: item.msgId, verdict: "error" };
}

interface QuietJudgeResult { judged: number; handoffs: number; errors: number; notice: string }

// The judge step. Fail-soft: nothing in here rejects; a failure is a `watchdog-quiet` row (`judge-error`, a fixed phrase and an exit code, never raw output) and the threads are tried again next tick.
// Message text is read here and goes only to `agent-check quiet` on stdin. A proof run reads and writes only its own database and alerted file, sends nothing and writes `watchdog-quiet-proof` rows.
async function judgeQuiet(now: number, items: QuietItem[], opts: { t3Db: string; alertedPath: string; proof: boolean }): Promise<QuietJudgeResult> {
  const result: QuietJudgeResult = { judged: 0, handoffs: 0, errors: 0, notice: "none" };
  const action = opts.proof ? "watchdog-quiet-proof" : "watchdog-quiet";
  const log = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => appendWorkflowLog("watchdog-hourly", outcome, detail, { action, ...extra });
  try {
    const p = commonPaths();
    const bin = findOnPath(p.sqliteBin);
    if (!bin) throw new Error("no sqlite3");
    const wanted = items.filter((i) => THREAD_ID_RE.test(i.threadId));
    if (wanted.length === 0) return result;
    const facts = new Map<string, Record<string, unknown>>();
    for (const r of await sqliteRows(bin, opts.t3Db, quietSelect(`t.thread_id IN (${wanted.map((i) => sqlQuote(i.threadId)).join(",")})`) + ";")) facts.set(String(r.thread_id), r);
    const sent: QuietItem[] = [];
    const payload: Record<string, unknown>[] = [];
    const skipped: string[] = [];
    for (const item of wanted) {
      const f = facts.get(item.threadId);
      if (!f) {
        skipped.push(item.threadId);
        continue;
      }
      // The thread's newest messages, newest first; the item's own message is found in code (message ids hold `%` and `:`, so they are never put in SQL).
      const msgs = await sqliteRows(bin, opts.t3Db, `SELECT m.rowid AS rid, m.message_id, m.role, COALESCE(json_extract(m.payload_json,'$.createdBy'),'') AS created_by
FROM orchestration_v2_projection_messages m WHERE m.thread_id = ${sqlQuote(item.threadId)} AND ${REAL_MESSAGE_SQL("m")} ORDER BY m.created_at DESC, m.message_id DESC LIMIT ${QUIET_MESSAGES_READ};`);
      const at = msgs.findIndex((m) => String(m.message_id) === item.msgId);
      if (at < 0) {
        skipped.push(item.threadId);
        continue;
      }
      const asOf = msgs.slice(at); // judged as of the item's message: a newer one is the next tick's key
      const agent = asOf.find((m) => m.role === "assistant");
      const inbound = asOf.find((m) => m.role === "user");
      const rids = [...new Set([agent, inbound].filter((m): m is Record<string, unknown> => m !== undefined).map((m) => Number(m.rid)))].filter((n) => Number.isInteger(n));
      const texts = new Map<number, string>();
      if (rids.length > 0) for (const t of await sqliteRows(bin, opts.t3Db, `SELECT rowid AS rid, json_extract(payload_json,'$.text') AS text FROM orchestration_v2_projection_messages WHERE rowid IN (${rids.join(",")});`)) texts.set(Number(t.rid), String(t.text ?? ""));
      sent.push(item);
      payload.push({
        threadId: item.threadId, messageId: item.msgId, step: item.step, title: String(f.title ?? ""), seat: String(f.seat ?? ""), quietMinutes: item.quietMinutes, lastRun: String(f.last_run ?? ""),
        openPrs: quietPrs(f.open_prs), pendingAsk: Number(f.pending_ask) === 1, scheduledTask: Number(f.scheduled) === 1,
        lastMessageFrom: quietAuthor(asOf[0]?.role, asOf[0]?.created_by), agentText: agent ? texts.get(Number(agent.rid)) ?? "" : "",
        inboundFrom: inbound ? quietAuthor("user", inbound.created_by) : "none", inboundText: inbound ? texts.get(Number(inbound.rid)) ?? "" : "",
      });
    }
    if (sent.length === 0) {
      if (skipped.length > 0) log("skipped", `${skipped.length} thread(s) not found as of their message`, { threads: skipped.map((threadId) => ({ threadId, outcome: "skipped" })) });
      return result;
    }
    let verdicts: { threadId: string; messageId: string; step: number; verdict: string }[] = [];
    let errored: { threadId: string; messageId: string; step: number }[] = [];
    try {
      const out = JSON.parse(await runText(p.quietBin, ["quiet"], { input: JSON.stringify({ threads: payload }), timeout: QUIET_JUDGE_TIMEOUT_MS }));
      if (!Array.isArray(out?.verdicts) || !Array.isArray(out?.errors)) throw new Error("bad shape");
      const known = new Set(sent.map((i) => `${i.threadId}|${i.msgId}|${i.step}`));
      const valid = ["done", "waiting", "handoff", "unclear"];
      verdicts = out.verdicts.filter((v: any) => v && valid.includes(v.verdict) && known.has(`${v.threadId}|${v.messageId}|${v.step}`));
      errored = out.errors.filter((e: any) => e && known.has(`${e.threadId}|${e.messageId}|${e.step}`));
    } catch (err) {
      const code = (err as { code?: unknown })?.code;
      log("judge-error", `the quiet judge failed${typeof code === "number" ? ` (exit ${code})` : ""}; the threads are tried again next tick`, { threads: sent.map((i) => ({ threadId: i.threadId, msgId: i.msgId, step: i.step })) });
      result.errors = sent.length;
      return result;
    }
    const verdictOf = new Map<string, string>();
    for (const v of verdicts) verdictOf.set(v.threadId, v.verdict);
    const handoffs = sent.filter((i) => verdictOf.get(i.threadId) === "handoff");
    // The notice: one message to the Coordinator thread for every handoff in the batch. No message text; the Coordinator can open the thread.
    let sendFailed = false;
    let noticeText = "";
    let sendWhy = "";
    let sendDetail = ""; // sendToThread's own bounded reason and route: they hold no message text, and without them a failed send cannot be diagnosed from the log
    let sendRoute = "none";
    if (handoffs.length > 0) {
      const lines = handoffs.map((i) => {
        const f = facts.get(i.threadId) ?? {};
        const prs = quietPrs(f.open_prs).map((x) => `${x.repo}#${x.number}`).join(", ");
        return `- "${String(f.title ?? "")}" (${i.threadId}): quiet ${i.quietMinutes} min, seat ${String(f.seat ?? "") || "unknown"}${prs ? `, open PRs ${prs}` : ""}`;
      });
      noticeText = `Watchdog: ${handoffs.length} quiet thread${handoffs.length === 1 ? "" : "s"} look${handoffs.length === 1 ? "s" : ""} stuck waiting on another agent.\n${lines.join("\n")}\nCheck whether the thread each one waits for has answered, and nudge it if not.`;
      if (opts.proof) result.notice = "proof";
      else {
        const coordinator = readThreadId().threadId;
        if (!coordinator) {
          sendFailed = true;
          sendWhy = "no Coordinator thread id; the notice was not sent";
        } else {
          const sent = await deliverNotice("quiet", coordinator, noticeText);
          sendFailed = !sent.ok;
          sendDetail = sent.ok ? "" : sent.detail;
          sendRoute = sent.route;
          sendWhy = "the notice to the Coordinator could not be sent; the next tick tries again";
        }
        result.notice = sendFailed ? "send-error" : "sent";
      }
    }
    // Save into a fresh read of the file (the scan step writes it too), and only the quiet keys.
    const alerted = readAlerted(opts.alertedPath);
    const counted = verdicts.length > 0 || sent.length <= 2;
    for (const i of sent) {
      const verdict = verdictOf.get(i.threadId);
      if (verdict !== undefined) {
        if (verdict === "handoff" && sendFailed) continue; // not saved: the next tick judges and sends it again
        alerted.quiet[i.threadId] = { key: `${i.msgId}|${i.step}`, msgId: i.msgId, verdict };
        delete alerted.quietTries[i.threadId];
      } else if (errored.some((e) => e.threadId === i.threadId && e.messageId === i.msgId && e.step === i.step)) {
        recordQuietFailure(alerted, i, now, counted);
      }
    }
    const problem = writeAlerted(opts.alertedPath, alerted);
    result.judged = verdicts.length;
    result.handoffs = handoffs.length;
    result.errors = errored.length;
    const threads = [
      ...verdicts.map((v) => ({ threadId: v.threadId, msgId: v.messageId, step: v.step, verdict: v.verdict })),
      ...errored.map((e) => ({ threadId: e.threadId, msgId: e.messageId, step: e.step, outcome: "error" })),
      ...skipped.map((threadId) => ({ threadId, outcome: "skipped" })),
    ];
    log("judged", `${verdicts.length} judged, ${handoffs.length} handoff, ${errored.length} failed${problem ? `; could not save the alerted file: ${problem}` : ""}`, { threads, notice: opts.proof ? noticeText || "none" : result.notice });
    if (sendFailed) log("send-error", sendWhy, { threads: handoffs.map((i) => i.threadId), route: sendRoute, sendDetail });
    return result;
  } catch (err) {
    result.errors = items.length;
    try {
      log("judge-error", `the quiet judge could not run${(err as Error)?.message === "no sqlite3" ? " (no sqlite3)" : ""}; the threads are tried again next tick`);
    } catch {
      // a log that cannot be written changes nothing
    }
    return result;
  }
}

// The open PRs as sqlite built them (`json_group_array` text): repo, number and whether T3 watches it. Anything that is not that shape gives none.
function quietPrs(raw: unknown): { repo: string; number: number; watched: boolean }[] {
  try {
    const list = JSON.parse(String(raw ?? "[]"));
    return (Array.isArray(list) ? list : []).map((x: any) => ({ repo: String(x?.repo ?? ""), number: Number(x?.number) || 0, watched: x?.watched === true || x?.watched === 1 }));
  } catch {
    return [];
  }
}

// L4 cap: an agent hold ends at most this long after its anchor (Trust 2.2a).
const HOLD_CAP_MS = 24 * 3_600_000;
// L2-L3: a liveness flag still open this long gets its one Main escalation.
const MAIN_ESCALATE_MS = 2 * 3_600_000;
type LedgerItem = { id: string; owner: string[]; parkedAt: number; unparkedAt: number; byOwner: boolean };

// Authorship belongs to the park event. A later edit, or an agent mentioning the owner in a reason, cannot grant an indefinite hold.
export function ownerAuthored(row: Record<string, unknown>, prior?: string): boolean {
  if (row.owner_hold === true || row.owner_held === true) return true;
  const actor = typeof row.parked_by === "string" ? row.parked_by.trim() : "";
  if (actor) return /^(owner|michael)$/i.test(actor);
  const event = Date.parse(String(row.parked_at));
  if (!Number.isFinite(event)) return false;
  if (Date.parse(String(row.updated_at)) === event) return /^(owner|michael)$/i.test(String(row.updated_by).trim());
  // A pane move replaces updated_by. Remember the observed actor only for this exact park event.
  return prior?.startsWith(`owner:${event}|`) === true;
}

function ledgerItems(rows: unknown[], prior: Record<string, string>, holds: Record<string, unknown>[]): LedgerItem[] {
  const str = (v: unknown): string => (typeof v === "string" ? v.trim() : "");
  const items: LedgerItem[] = [];
  rows.forEach((row, index) => {
    if (typeof row !== "object" || row === null) return;
    const w = row as Record<string, unknown>;
    if (str(w.closed_at) || str(w.hidden_at) || str(w.status).toLowerCase() === "done") return;
    const owner = [...new Set([w.pane, w.conversation].map(stripT3Prefix).filter(Boolean))];
    const name = str(w.name);
    const id = `ledger:${name || `row-${index + 1}`}`;
    const parkedAt = Date.parse(str(w.parked_at));
    const unparkedAt = Date.parse(str(w.unparked_at));
    // Ledger IDs are numeric on some hosts. Older hold records have only the workstream name.
    const ledgerId = String(w.id ?? "").trim();
    const marked = holds.some(h => h.owner_hold === true && Date.parse(str(h.parked_at)) === parkedAt &&
      ((ledgerId !== "" && String(h.id ?? "").trim() === ledgerId) || (name !== "" && str(h.name) === name)));
    const byOwner = marked || ownerAuthored(w, prior[id]);
    const park = str(w.status).toLowerCase() === "parked" && Number.isFinite(parkedAt)
      && (!str(w.unparked_at) || parkedAt > unparkedAt) && (byOwner || (str(w.parked_why) && owner.length));
    items.push({
      id, owner, unparkedAt,
      parkedAt: park ? parkedAt : NaN, byOwner: Boolean(park) && byOwner,
    });
  });
  return items;
}

// A state-only park starts when its reference appears in a parked list or section.
// Moving the reference elsewhere ends the episode, even if its owner record remains on disk.
export function holdSnapshot(rows: unknown[], state: string | undefined, now: number, prior: Record<string, string>, ownerHolds: Record<string, unknown>[] = []) {
  const items = ledgerItems(rows, prior, ownerHolds);
  const threads = new Set<string>();
  const heldItems = new Set<string>();
  const anchors: Record<string, string> = {};
  const parked = new Map<string, boolean>();
  const stateOwner = new Set<string>();
  for (const hold of ownerHolds) {
    if (hold.owner_hold !== true || hold.id != null) continue;
    const at = Date.parse(String(hold.parked_at));
    if (!Number.isFinite(at) || at > now) continue;
    for (const ref of [hold.name, hold.thread]) {
      const id = stripT3Prefix(ref);
      const key = `state:${id}`;
      // An owner can park before the first scan. Only a release invalidates the record.
      if (id && at > Number(prior["released:" + key] ?? -Infinity)) stateOwner.add(key);
    }
  }
  const parkLabel = /^(?:(owner|intentionally)[\s\p{P}]+)?(?:parked|held|on[\s\p{P}]+hold|hold)\b/iu;
  let section: RegExpExecArray | null = null;
  for (const line of (state ?? "").split(/\r?\n/)) {
    const entry = /^\s*(#{1,6}|[-*+])\s+(.+)$/.exec(line);
    if (!entry) continue;
    const text = entry[2].replace(/^[*_]+/, "");
    let label = parkLabel.exec(text);
    if (entry[1].startsWith("#")) section = label;
    else if (label && !/^\s*(?:\([^)]*\)\s*)?(?:[:：]|\*\*|__)/.test(text.slice(label[0].length))) label = null;
    const heading = label ?? section;
    if (!heading) continue;
    for (const [, ref] of line.matchAll(/`([^`]+)`/g)) {
      const id = stripT3Prefix(ref);
      if (THREAD_ID_RE.test(id)) parked.set(id, parked.get(id) || heading[1]?.toLowerCase() === "owner");
    }
  }
  const active = (key: string, at: number, byOwner: boolean, item?: LedgerItem) => {
    // Older records stored an evidence hash before the timestamp.
    const saved = Number(prior[key]?.split("|").pop());
    // A release between scans ends the old clock. Editing a park without releasing it cannot renew it.
    const released = item && item.unparkedAt >= saved && item.unparkedAt < at;
    const anchor = Math.min(Number.isFinite(saved) && !released ? saved : now, at, now);
    anchors[key] = item?.byOwner ? `owner:${at}|${anchor}` : String(anchor);
    return byOwner || stateOwner.has(key) || now < anchor + HOLD_CAP_MS;
  };
  for (const item of items) {
    const matches = [item.id, item.id.slice(7), ...item.owner].filter(id => parked.has(id));
    if (matches.length && !Number.isFinite(item.parkedAt)) item.parkedAt = now;
    if (!Number.isFinite(item.parkedAt)) continue;
    // A Markdown label cannot turn a ledger park into an indefinite owner hold.
    const held = active(item.id, item.parkedAt, item.byOwner, item);
    if (held) {
      heldItems.add(item.id);
      for (const thread of item.owner) threads.add(thread);
    }
    for (const id of matches) parked.delete(id);
  }
  for (const [id, byOwner] of parked) if (active(`state:${id}`, now, byOwner)) threads.add(id);
  for (const [key, value] of Object.entries(prior)) {
    if (key.startsWith("released:state:")) anchors[key] ??= value;
    if (state !== undefined && key.startsWith("state:") && !(key in anchors)) anchors["released:" + key] = String(now);
  }
  return { items, heldItems, threads, anchors };
}

async function ledgerWorkstreamsSource(ledgerBin: string): Promise<{ rows?: unknown[]; status: "missing" | "ok" | "error"; detail: string }> {
  const bin = findOnPath(ledgerBin);
  if (!bin) return { status: "missing", detail: "" };
  const run = await runCommandResult(bin, ["list", "workstreams", "--json"], { timeout: LEDGER_TIMEOUT_MS, env: { ...process.env, PATH: checkPath() } });
  if (run.timedOut || run.code !== 0) return { status: "error", detail: "ledger list workstreams failed or timed out" };
  let parsed: unknown;
  try {
    parsed = JSON.parse(run.stdout);
  } catch {
    return { status: "error", detail: "ledger list workstreams output is not JSON" };
  }
  if (!Array.isArray(parsed)) return { status: "error", detail: "ledger list workstreams output is not a list" };
  return { status: "ok", detail: "", rows: parsed };
}


// Reads T3's database read-only, because `thread show` failed or timed out in many scans and a thread that cannot be read is never flagged. Falls back to `thread show` only when sqlite3 or the database is absent: live when it has an active run, background tasks, a blocked thread wait or a pending request. A thread that is gone (the CLI says "is no longer available", as the scratch probe showed) is "missing", which counts toward the flag.
// T3 keeps a helper "running" until its result reaches the parent, also when that never happens. So a helper counts only while its own thread has an open run; the item of type "subagent" repeats that record and is not read.
async function threadLiveState({ sqliteBin, t3Db, t3Bin }: Pick<ReturnType<typeof watchdogPaths>, "sqliteBin" | "t3Db" | "t3Bin">, id: string): Promise<"live" | "idle" | "missing" | "timeout"> {
  const bin = findOnPath(sqliteBin);
  if (bin && fs.existsSync(t3Db)) {
    const [row] = await sqliteRows(bin, t3Db, `
      SELECT EXISTS (SELECT 1 FROM orchestration_v2_projection_subagents s
                     WHERE s.thread_id = t.thread_id AND s.status = 'running'
                       AND (s.child_thread_id IS NULL OR EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r
                                                                 WHERE r.thread_id = s.child_thread_id AND ${OPEN_RUN_SQL})))
          OR EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items i
                     WHERE i.thread_id = t.thread_id AND i.type IN ('command_execution','dynamic_tool')
                       AND i.status IN ('pending','running','waiting'))
          OR EXISTS (SELECT 1 FROM orchestration_v2_projection_provider_threads w
                     WHERE w.provider_thread_id = json_extract(t.payload_json, '$.activeProviderThreadId')
                       AND json_array_length(w.payload_json, '$.pendingBackgroundTasks') > 0)
          OR EXISTS (SELECT 1 FROM json_each(t.payload_json, '$.pullRequests') l
                     WHERE json_type(l.value, '$.watch') = 'object') AS bg,
             EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items i
                     WHERE i.thread_id = t.thread_id AND i.type = 'link_request' AND i.status = 'waiting') AS blocked,
             EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r
                     WHERE r.thread_id = t.thread_id AND ${OPEN_RUN_SQL}) AS active_run,
             EXISTS (SELECT 1 FROM orchestration_v2_projection_runtime_requests q
                     WHERE q.thread_id = t.thread_id AND q.status = 'pending') AS pending_req
      FROM orchestration_v2_projection_threads t
      WHERE t.thread_id = ${sqlQuote(id)} AND t.deleted_at IS NULL;`);
    if (!row) return "missing";
    return row.bg || row.blocked || row.active_run || row.pending_req ? "live" : "idle";
  }
  const run = await runCommandResult(t3Bin, ["thread", "show", "--messages", "1", "--json", id], { timeout: LEDGER_TIMEOUT_MS });
  if (run.timedOut) return "timeout";
  let parsed: unknown = null;
  try {
    parsed = JSON.parse(run.stdout);
  } catch {
    parsed = null;
  }
  const t = parsed && typeof parsed === "object" ? (parsed as { thread?: unknown }).thread : null;
  if (!t || typeof t !== "object") {
    if (/no longer available|not found|does not exist|no such thread/i.test(`${run.stdout}\n${run.stderr}`)) return "missing";
    throw new Error(run.code !== 0 ? `thread show exited ${run.code}` : "thread show has no thread");
  }
  const th = t as Record<string, unknown>;
  const bg = th.pendingBackgroundTasks;
  const busy = (typeof th.activeRunId === "string" && th.activeRunId !== "") || (Array.isArray(bg) ? bg.length > 0 : Number(bg) > 0) || th.blockedOnThreadWait === true || Number(th.pendingRequestCount) > 0;
  return busy ? "live" : "idle";
}

// Returns the items still open, the ones new or changed since the last alert (alerted.liveness keeps item -> evidence, so an unchanged flag raises no second notice), and the items cleared since.
// A failed thread read is a named error, and that item is neither flagged nor cleared on it.
// `askRefs` (L6) are the threads an open ask points at: an item waiting on its owner is not stalled.
const threadReadKey = (item: string, task: string): string => `thread-read|${item}|${task}`;
const STALL_FLAG_KINDS = new Set(["missing-handoff", "hold-expired"]);
const evidenceHash = (evidence: string): string => createHash("sha256").update(evidence).digest("hex").slice(0, 16);
// `dest` is the configured Coordinator thread (readThreadId), the destination a flag's notice is keyed to.
async function ledgerLiveness(items: LedgerItem[], held: Set<string>, p: ReturnType<typeof watchdogPaths>, now: number, alerted: Alerted, askRefs: Set<string> = new Set(), dest = ""): Promise<{ open: string[]; unknown: Set<string>; fresh: string[]; cleared: string[]; errors: { key: string; detail: string }[]; threadsRead: Set<string>; threadsWanted: Set<string>; ledgerTimeouts: number; early: string[] }> {
  const since = now - stallMinutes() * 60_000;
  const stallMs = stallMinutes() * 60_000;
  // Trust 2.2a liveness false alert: each stall flag still saved (open now, or cleared by this pass), with its tasks and alert time. The tasks come from the saved flag (`<kind>|<tasks>|coordinator`), read before this pass rewrites it.
  const episodes = Object.keys(alerted.liveSince)
    .map((id) => {
      const parts = (alerted.liveness[id] ?? "").split("|");
      return { id, kind: parts[0] ?? "", tasks: (parts[1] ?? "").split(",").filter((t) => t !== ""), at: Date.parse(alerted.liveSince[id]) };
    })
    .filter((e) => STALL_FLAG_KINDS.has(e.kind) && e.tasks.length > 0 && Number.isFinite(e.at));
  const episodeTasks = new Map<string, { id: string; at: number }[]>();
  for (const e of episodes) for (const t of e.tasks) episodeTasks.set(t, [...(episodeTasks.get(t) ?? []), { id: e.id, at: e.at }]);
  const wanted = new Set([...items.flatMap((item) => item.owner), ...episodeTasks.keys()]);
  const lastLog = new Map<string, number>();
  const early = new Set<string>();
  if (wanted.size > 0 && fs.existsSync(p.agentCheckLog)) {
    for (const line of readLines(p.agentCheckLog)) {
      let row: Record<string, unknown>;
      try {
        row = JSON.parse(line);
      } catch {
        continue;
      }
      const session = typeof row.session === "string" ? row.session : "";
      const at = rowTime(row);
      if (wanted.has(session) && Number.isFinite(at)) lastLog.set(session, Math.max(lastLog.get(session) ?? -Infinity, at));
      // Every row is tested against each episode, not only the newest one, so a later row cannot hide an earlier qualifying one.
      for (const e of episodeTasks.get(session) ?? []) if (at >= e.at - stallMs && at < e.at) early.add(e.id);
    }
  }
  const open: string[] = [];
  const fresh: string[] = [];
  const unknown = new Set<string>();
  const errors: { key: string; detail: string }[] = [];
  // The owner threads of the items that are still open, and the ones really read in this pass, both by the key their read error is saved under.
  const threadsWanted = new Set(items.flatMap((item) => item.owner.map((task) => threadReadKey(item.id, task))));
  const threadsRead = new Set<string>();
  let ledgerTimeouts = 0;
  // Keeps an item open. Its evidence is remembered, so the same flag raises one notice, not one per scan.
  // The key is `<kind>|<tasks>|<evidence hash>|<destination>`. The kind and tasks stay first (the episode lookup above reads them there), so a change of any part is a new notice.
  const flag = (id: string, evidence: string): void => {
    const key = `${evidence}|${evidenceHash(evidence)}|${dest}`;
    open.push(id);
    if (alerted.liveness[id] !== key) {
      fresh.push(id);
      alerted.liveness[id] = key;
    }
  };
  for (const item of items) {
    if (held.has(item.id)) continue;
    const holdPassed = Number.isFinite(item.parkedAt);
    let live = item.owner.some((task) => (lastLog.get(task) ?? -Infinity) >= since);
    let readFailed = false;
    for (const task of item.owner) {
      if (live) break;
      try {
        const state = await threadLiveState(p, task);
        if (state === "timeout") {
          ledgerTimeouts++;
          readFailed = true;
          errors.push({ key: threadReadKey(item.id, task), detail: `thread-read ${item.id} (thread ${task}): thread show timed out` });
        } else {
          threadsRead.add(threadReadKey(item.id, task));
        }
        live = state === "live";
      } catch (err) {
        readFailed = true;
        errors.push({ key: threadReadKey(item.id, task), detail: `thread-read ${item.id} (thread ${task}): ${String((err as Error).message ?? err).split("\n")[0]}` });
      }
    }
    if (readFailed) {
      unknown.add(item.id);
      continue;
    }
    if (live) continue;
    // L6: an open ask (or an open owner question) that points at one of the item's threads means it is waiting on the owner, not stalled.
    if (item.owner.some((task) => matchesOwnerWaitRef(task, askRefs))) continue;
    flag(item.id, `${holdPassed ? "hold-expired" : "missing-handoff"}|${item.owner.join(",")}`);
  }
  const cleared: string[] = [];
  for (const id of Object.keys(alerted.liveness)) {
    if (open.includes(id) || unknown.has(id)) continue;
    delete alerted.liveness[id];
    cleared.push(id);
  }
  return { open, unknown, fresh, cleared, errors, threadsRead, threadsWanted, ledgerTimeouts, early: [...early] };
}

// Threads waiting at an open gate or decision are not stalled.
// A file that is missing means no gate is open. A file that is there but cannot be read is an `error`, never "no gate open".
function readOpenGates(file: string): { owners: Set<string>; error: string } {
  const owners = new Set<string>();
  const isMap = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === "object" && !Array.isArray(value);
  let data: unknown;
  try {
    data = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    // A parse error can include part of the input. Keep it out of notices.
    const missing = (err as { code?: unknown })?.code === "ENOENT";
    return { owners, error: missing ? "" : err instanceof SyntaxError ? "invalid JSON" : "cannot read open items" };
  }
  if (!isMap(data) || !isMap(data.items)) return { owners, error: "expected an items map" };
  for (const v of Object.values(data.items)) {
    if (!isMap(v) || typeof v.kind !== "string" || !v.kind.trim() ||
        (v.ownerThread != null && typeof v.ownerThread !== "string") ||
        (v.kind === "gate" && v.runId != null && typeof v.runId !== "string")) {
      // Do not use a partial list of holds when a later entry is corrupt.
      return { owners: new Set(), error: "invalid open item" };
    }
    if (v.kind === "paused-run") continue;
    const owner = stripT3Prefix(v.ownerThread);
    if (owner !== "") owners.add(owner);
  }
  return { owners, error: "" };
}

// One path for every watchdog notice (Trust 2.2a): capped at 8,000 characters with a unique marker and a path to the full text, and each send is logged.
const NOTICE_CAP = 8_000;
type SendResult = Awaited<ReturnType<typeof sendToThread>>;
const READBACK_WAIT_MS = 30 * 60_000;
const READBACK_WINDOWS = [50, 100, 200, 400, 800];
const DELIVERY_KEEP_MS = 24 * 60 * 60_000;
type ThreadMessage = { role?: unknown; runId?: unknown; text?: unknown };
const messageSha = (m: ThreadMessage): string => createHash("sha256").update(String(m.text ?? "")).digest("hex");

// The newest `n` messages of a thread, oldest first. Null when the read fails or the output is not the expected shape.
async function threadMessages(t3Bin: string, dest: string, n: number): Promise<{ messages: ThreadMessage[]; activeRunId?: unknown } | null> {
  const run = await runCommandResult(t3Bin, ["thread", "show", "--messages", String(n), "--json", dest], { timeout: LEDGER_TIMEOUT_MS });
  if (run.timedOut || run.code !== 0) return null;
  try {
    const parsed = JSON.parse(run.stdout) as { messages?: unknown; thread?: { messages?: unknown; activeRunId?: unknown } } | null;
    const msgs = Array.isArray(parsed?.messages) ? parsed?.messages : Array.isArray(parsed?.thread?.messages) ? parsed?.thread?.messages : null;
    if (!Array.isArray(msgs)) return null;
    // A message is an object with text (a string) and runId (a string, or null). Any other shape is a malformed read, never a boundary. An empty list is valid (the empty boundary).
    const wellFormed = (m: unknown): boolean => typeof m === "object" && m !== null && !Array.isArray(m) && typeof (m as ThreadMessage).text === "string" && ((m as ThreadMessage).runId === null || typeof (m as ThreadMessage).runId === "string");
    return msgs.every(wellFormed) ? { messages: msgs as ThreadMessage[], activeRunId: parsed?.thread?.activeRunId } : null;
  } catch {
    return null;
  }
}

// The anchor taken just before a send: the newest message, or an explicit empty boundary, or unknown (the read failed).
async function preSendAnchor(t3Bin: string, dest: string): Promise<{ anchor: DeliveryAnchor; runId: string; sha: string }> {
  const first = await threadMessages(t3Bin, dest, 1);
  const unknown = { anchor: "unknown" as const, runId: "", sha: "" };
  if (!first) return unknown;
  const newest = first.messages.at(-1);
  if (!newest) return { anchor: "empty", runId: "", sha: "" };
  // The server may replace an assistant's in-progress text. Only then, look back
  // for the most recent stable user message before sending to this destination.
  if (newest.role === "assistant" && first.activeRunId && newest.runId === first.activeRunId) {
    for (const n of READBACK_WINDOWS) {
      const page = await threadMessages(t3Bin, dest, n);
      if (!page) return unknown;
      const user = page.messages.findLast((m) => m.role === "user");
      if (user) return typeof user.runId === "string" && user.runId ? { anchor: "anchor", runId: user.runId, sha: messageSha(user) } : unknown;
      if (page.messages.length < n) break;
    }
    return unknown;
  }
  return { anchor: "anchor", runId: String(newest.runId ?? ""), sha: messageSha(newest) };
}

// Confirms only when the saved marker is in the saved destination after the anchor, in a complete read. A complete read holds the anchor (kind anchor) or
// is a whole thread shorter than the window (kind empty). "incomplete" (a failed read, a window still full at the largest size, or an unknown anchor) never confirms.
async function readbackOnce(t3Bin: string, d: DeliveryRecord): Promise<"confirmed" | "pending" | "incomplete"> {
  if (d.anchor === "unknown" || d.anchor === "off") return "incomplete";
  for (const n of READBACK_WINDOWS) {
    const page = await threadMessages(t3Bin, d.dest, n);
    if (!page) return "incomplete";
    const msgs = page.messages;
    const anchorIdx = d.anchor === "anchor" ? msgs.findIndex((m) => String(m.runId ?? "") === d.anchorRunId && messageSha(m) === d.anchorSha) : -1;
    const complete = d.anchor === "anchor" ? anchorIdx >= 0 : msgs.length < n;
    if (complete) {
      const markerIdx = msgs.findIndex((m) => String(m.text ?? "").includes(d.marker));
      if (markerIdx < 0) return "pending";
      return d.anchor === "anchor" && anchorIdx >= markerIdx ? "incomplete" : "confirmed";
    }
    if (msgs.length < n) return "incomplete"; // the anchor is missing from a whole thread
  }
  return "incomplete";
}

// Read-modify-write of the delivery list in watchdog-alerted.json. `fn` also gets the saved state, for a mark that must be saved together with its delivery record. Records older than a day are dropped unless still pending.
function mutateDeliveries(file: string, fn: (list: DeliveryRecord[], saved: Alerted) => void): void {
  const alerted = readAlerted(file);
  const list = alerted.deliveries ?? [];
  fn(list, alerted);
  const now = watchdogNow();
  alerted.deliveries = list.filter((d) => d.outcome === "pending" || now - d.sentAt < DELIVERY_KEEP_MS);
  writeAlerted(file, alerted);
}

// A settled record drops its full text.
function settle(list: DeliveryRecord[], markers: string[], outcome: DeliveryRecord["outcome"]): void {
  for (const d of list) if (markers.includes(d.marker)) Object.assign(d, { outcome, body: "" });
}

// Later scans: each pending send is read back. Not confirmed after 30 minutes: log readback-failed, count it, and retry once with a fresh marker.
// A notice about stopped work ends in one of three ways: it is seen, all of its stalled items are gone, or it is told again (the retry, then the owner's card). It is never dropped for its age.
// `unseen` collects the notices this pass gave up on. The caller settles them in the write that also keeps their lines as untold (saveScan), so a stop before it or after it tells them again and loses none.
// A notice that was sent again is settled in the write that saves its repeat, so a stop never repeats it twice.
async function readbackPass(found: Candidates, deliveries: DeliveryRecord[], unresolved: ReadonlySet<string> | undefined, unseen: string[]): Promise<void> {
  const p = commonPaths();
  const now = watchdogNow();
  for (const d of deliveries) {
    if (d.outcome !== "pending") continue;
    const set = (outcome: DeliveryRecord["outcome"]) => mutateDeliveries(p.alertedPath, (list) => settle(list, [d.marker], outcome));
    // Older relay sends waited for a receipt from a thread in another environment.
    if (d.route === undefined && d.anchor === "unknown" && isRelayTarget(d.dest)) {
      set("superseded");
      appendWorkflowLog("watchdog-hourly", "superseded", "relay destination cannot be read back locally", { action: "watchdog-readback", kind: d.kind, marker: d.marker });
      continue;
    }
    // Old delivery records can outlive their scan, or refer to a park that has since been confirmed.
    const retired = !WATCHDOG_KINDS.has(d.kind) && d.kind !== "coordinator-reply";
    const tracksLiveness = d.kind === "liveness" || d.kind === "main-escalation";
    const resolved = tracksLiveness && unresolved !== undefined && d.items?.length && d.items.every(id => !unresolved.has(id));
    const expired = !tracksLiveness && !STOPPED_WORK_KINDS.has(d.kind) && now - d.sentAt >= DELIVERY_KEEP_MS;
    if (retired || resolved || expired) {
      set("superseded");
      appendWorkflowLog("watchdog-hourly", "superseded", d.marker, { action: "watchdog-readback", kind: d.kind });
      continue;
    }
    const res = await readbackOnce(p.t3Bin, d);
    if (res === "confirmed") {
      set("confirmed");
      appendWorkflowLog("watchdog-hourly", "confirmed", `${d.kind} ${d.marker}`, { action: "watchdog-readback", kind: d.kind, destination: d.dest, marker: d.marker, attempt: d.attempt, anchor: d.anchor });
    } else if (now - d.sentAt >= READBACK_WAIT_MS) {
      // Every failed read-back counts once in readbackFailures, a card's own included. A card's is also counted apart (cardReadbackFailures, and cardNoticeFailures as a diagnostic), and only the rest can open a card.
      found.readbackFailures += 1;
      if (d.kind === "watchdog-alert") {
        found.cardReadbackFailures += 1;
        found.cardNoticeFailures += 1;
      } else {
        (found.failureIds ??= []).push(failureDigest(`readback|${d.kind}|${d.dest}|${d.marker}`));
      }
      appendWorkflowLog("watchdog-hourly", "readback-failed", `${d.kind} not read back in its destination`, { action: "watchdog-readback", kind: d.kind, destination: d.dest, marker: d.marker, attempt: d.attempt, anchor: d.anchor, items: d.items ?? [] });
      // The one retry: a fresh marker and the same full text, in the same destination. Only a first attempt that kept its text retries; a second failure stays open.
      // The retry repeats what was seen then, and says so: nobody looks at every named thing again before it.
      // A card's own missing receipt is diagnostic only. Retrying it would wake a quiet Coordinator.
      if (d.kind !== "watchdog-alert") {
        const age = STOPPED_WORK_KINDS.has(d.kind) ? `First sent ${new Date(d.sentAt).toISOString()} and not confirmed, so this may have cleared since.\n` : "";
        const retried = d.attempt === 1 && d.body !== "" && (await deliverNotice(d.kind, d.dest, `${age}${d.body}`, 2, { items: d.items ?? [], repeats: d.marker, subject: d.subject })).ok;
        if (retried) continue;
        noteLostNotice(found, d.kind, d.items ?? [], true);
      }
      unseen.push(d.marker);
    }
  }
}

// Notices cut to the cap, counted by sweepDeliveries at the end of the scan: the scan row's noticeCut. A send made after a scan row (the card and open-items notices) is counted in the next scan.
let scanNoticeCuts = 0;
// True from the start of scanCandidates until its sweep (see scanCandidates). A send made in that window is counted by that scan; one made after it counts its failure on its own log row.
let scanActive = false;

// The pre-send anchor of one thread (preSendAnchor's result).
type PreSend = Awaited<ReturnType<typeof preSendAnchor>>;
// The command runner for one send. sendToThread calls it for each direct `t3 thread send <id> -` it makes: the id asked for, and the id t3 suggests after a failed first try.
type SendRunner = Parameters<typeof sendToThread>[0];
// Before each direct send, the target's own pre-send anchor is read into `anchors` (when `readAnchors` is on), so the thread the text lands on has its own boundary.
// The read is here because sendToThread has chosen the direct route by now: a relay send never reads the Coordinator locally. Attempt 2 (the one retry) follows no suggestion: it stays at its saved destination.
// Exit 130 (Watchdog kinds only: `exits` is a map, not null): a direct send to the saved destination that exits 130 is noted in `exits`, and its stderr is replaced by a neutral line,
// so the shared client cannot read a suggested id from it and send again. deliverNotice decides whether the send was delivered, by one read-back. Other commands pass through unchanged.
// Every other command passes through to runIntentCommand unchanged.
type Exit130 = { code: number; stderr130: string };
function anchoredRunner(t3Bin: string, dest: string, attempt: number, readAnchors: boolean, anchors: Map<string, PreSend>, exits: Map<string, Exit130> | null): SendRunner {
  return async (bin: string, args: string[], opts: { timeout: number; input?: string }) => {
    const direct = args.length === 4 && args[0] === "thread" && args[1] === "send" && args[3] === "-";
    if (direct && args[2] !== dest && attempt !== 1) return { code: 1, stdout: "", stderr: "a retry stays at its saved destination" };
    if (direct && readAnchors) {
      let at: PreSend;
      try {
        at = await preSendAnchor(t3Bin, args[2]);
      } catch {
        at = { anchor: "unknown", runId: "", sha: "" };
      }
      anchors.set(args[2], at);
    }
    const res = await runIntentCommand(bin, args, opts);
    if (exits === null || !direct || args[2] !== dest || res.code !== 130) return res;
    // The first stderr line is kept for the log only. The message body is on stdin, never in stderr.
    const stderr130 = String(res.stderr).trim().split("\n")[0].slice(0, 160);
    exits.set(dest, { code: 130, stderr130 });
    return { ...res, stderr: "t3 exit 130" };
  };
}

// The Watchdog notice kinds whose direct send may be confirmed after a 130 exit. The shared steward reply (coordinator-reply) is not listed and keeps its exit handling unchanged.
const WATCHDOG_KINDS = new Set(["watchdog-alert", "stuck-work", "liveness", "quiet", "main-escalation", "open-items"]);

// Every send is saved (a failed one at once, counted once by sweepDeliveries). `extra.items` names the flags or items the notice is about.
// `extra.once` is a line of the notice that is said once: it is on the log row, but not in the retry. `rest` is the notice without it; with no rest, nothing is read back.
// `textLost` in the answer: the notice was cut and its full text could not be saved, so what is past the cut reached nobody. The notice says so.
async function deliverNotice(kind: string, dest: string, text: string, attempt = 1, extra: { items?: string[]; once?: { line: string; rest: string }; subject?: DeliveryRecord["subject"]; repeats?: string; told?: (saved: Alerted) => void } = {}): Promise<SendResult & { textLost: boolean }> {
  const p = commonPaths();
  const readback = !watchdogCheckOff("STEWARD_WATCHDOG_READBACK");
  const w130 = WATCHDOG_KINDS.has(kind); // only Watchdog's own kinds read back a 130 exit
  // The relay verifies delivery with a nonce. Its Coordinator thread cannot be read locally.
  const readAnchors = readback && dest !== "" && !isRelayTarget(dest);
  const marker = `wd-${kind}-${watchdogNow().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  const suffix = `\n\n[${marker}]`;
  let cutBody = text;
  let noticeCut = 0;
  let fullPath = "";
  let textLost = false;
  if (text.length + suffix.length > NOTICE_CAP) {
    noticeCut = 1;
    const dir = path.join(path.dirname(LOG_PATH), "watchdog-notices");
    const full = path.join(dir, `${marker}.txt`);
    try {
      fs.mkdirSync(dir, { recursive: true });
      fs.writeFileSync(full, text);
      fullPath = full;
    } catch {
      textLost = true; // the cut notice still goes out
    }
    const tail = `\n[cut: ${text.length} characters; ${textLost ? "the full text could not be saved" : `full text at ${full}`}]`;
    cutBody = text.slice(0, NOTICE_CAP - suffix.length - tail.length) + tail;
  }
  const sentAt = watchdogNow();
  // sendToThread sends through anchoredRunner: each thread it sends to directly gets its own anchor read first. A relay send names no direct id.
  const anchors = new Map<string, PreSend>();
  const exits = w130 ? new Map<string, Exit130>() : null;
  const inScan = scanActive; // read before the send: it says whether the scan that is running will count this send
  const runner = anchoredRunner(p.t3Bin, dest, attempt, readAnchors, anchors, exits);
  const sent: SendResult = dest === "" ? { ok: false, detail: "no Coordinator thread id; the notice was not sent", route: "direct" } : await sendToThread(runner, dest, `${cutBody}${suffix}`);
  // The thread the text landed on: a suggested id only when the send succeeded there. Its boundary is the anchor read for that thread before its own send.
  // Routing can change after the relay check above. A direct send without its boundary stays unconfirmed.
  const localReadback = readback && sent.route !== "relay";
  const landed = sent.ok && typeof sent.threadIdUsed === "string" && sent.threadIdUsed !== "" ? sent.threadIdUsed : dest;
  const boundary = localReadback ? anchors.get(landed) ?? null : null;
  const anchorKind: DeliveryAnchor = localReadback && dest !== "" ? boundary?.anchor ?? "unknown" : "off";
  const anchorRunId = boundary === null ? "" : boundary.runId;
  const anchorSha = boundary === null ? "" : boundary.sha;
  // Exit 130 on a direct send to the saved destination: the send may have been delivered. One read-back at that destination, after its own pre-send anchor, decides.
  // A failed read, an unknown or disabled anchor, or a marker that is not there yet all leave the send failed. Nothing is sent again.
  const exit130 = w130 && !sent.ok && sent.route === "direct" && exits?.get(dest)?.code === 130;
  let rb: "confirmed" | "pending" | "incomplete" | "off" = "off";
  if (exit130 && readAnchors) {
    const probe: DeliveryRecord = { kind, dest, marker, sentAt, attempt, outcome: "pending", anchor: anchorKind, anchorRunId, anchorSha, body: "" };
    try {
      rb = await readbackOnce(p.t3Bin, probe);
    } catch {
      rb = "incomplete";
    }
  }
  const confirmed = exit130 && rb === "confirmed";
  // A confirmed send is a delivered send: no failure, and the card has no NOT NOTIFIED prefix. The underlying flag is not cleared here.
  const res: SendResult = confirmed ? { ...sent, ok: true, detail: "t3 exit 130; delivery confirmed by read-back" } : sent;
  const outcome: DeliveryRecord["outcome"] = confirmed ? "confirmed" : !res.ok ? "not-sent" : localReadback && extra.once?.rest !== "" ? "pending" : "sent";
  mutateDeliveries(p.alertedPath, (list, saved) => {
    if (res.ok) extra.told?.(saved);
    if (res.ok && extra.repeats !== undefined) settle(list, [extra.repeats], "readback-failed");
    list.push({ kind, dest: landed, marker, sentAt, attempt, outcome, anchor: anchorKind, anchorRunId, anchorSha, body: outcome === "pending" && attempt === 1 && kind !== "watchdog-alert" ? extra.once?.rest ?? text : "", noticeCut, fullPath, counted: !inScan, cutCounted: false, items: extra.items ?? [], ...(extra.subject ? { subject: extra.subject } : {}), route: res.route, ...(exit130 ? { exitCode: 130, readback: rb } : {}) });
  });
  // The failure is counted on this row at once. In a scan the same failure is also counted in that scan (sweepDeliveries), once.
  const failed = res.ok ? 0 : 1;
  appendWorkflowLog("watchdog-hourly", res.ok ? "sent" : "not-sent", `${kind} ${res.ok ? "" : res.detail}`.trim().slice(0, 240), {
    action: "watchdog-delivery",
    kind,
    marker,
    route: res.route,
    attempt,
    noticeCut,
    destination: landed,
    time: new Date(sentAt).toISOString(),
    anchor: anchorKind,
    items: [...(extra.items ?? []), ...(extra.once ? [extra.once.line] : [])],
    countedIn: inScan ? "scan" : "event",
    notifyFailures: failed,
    cardNoticeFailures: kind === "watchdog-alert" ? failed : 0,
    ...(exit130 ? { exitCode: 130, readback: rb, stderr130: exits?.get(dest)?.stderr130 ?? "" } : {}),
  });
  return { ...res, textLost };
}

// Counts, once each, the failed sends not yet counted (counted false: a card's failed send is counted apart) and the cut notices not yet counted (cutCounted false). The scan calls it at its end, so a send made in the scan is counted in that scan,
// and a send made after the scan row (the card, open items, the quiet notice) has its failure counted on its own log row, and its cut in the next scan. The file is written at once, so a count is never repeated.
function sweepDeliveries(file: string): { notify: number; card: number; cut: number } {
  const out = { notify: 0, card: 0, cut: 0 };
  mutateDeliveries(file, (list) => {
    for (const d of list) {
      // A record from before cutCounted existed counts its cut only while it is uncounted, as it did before.
      const cutDue = d.cutCounted === false || (d.cutCounted === undefined && d.counted === false);
      if (d.counted === false) {
        d.counted = true;
        if (d.outcome === "not-sent") {
          if (d.kind === "watchdog-alert") out.card += 1;
          else out.notify += 1;
        }
      }
      if (cutDue) {
        d.cutCounted = true;
        if ((d.noticeCut ?? 0) > 0) out.cut += 1;
      }
    }
  });
  return out;
}

// The scan's own sends are counted by this scan: scanActive is on from the start until the sweep, and off again even if the scan throws.
type MainCheck = (now: number, state: Record<string, string>) => Promise<string[]>;
type MergeGapCheck = (now: number, told?: string) => Promise<MergeGap | undefined>;
async function scanCandidates(now: number, paths: ReturnType<typeof watchdogPaths>, mainCheck: MainCheck, mergeGapCheck?: MergeGapCheck): Promise<Candidates> {
  scanActive = true;
  try {
    return await scanCandidatesBody(now, paths, mainCheck, mergeGapCheck);
  } finally {
    scanActive = false;
  }
}

async function scanCandidatesBody(now: number, p: ReturnType<typeof watchdogPaths>, mainCheck: MainCheck, mergeGapCheck?: MergeGapCheck): Promise<Candidates> {
  scanNoticeCuts = 0;
  const cutoff = now - WATCHDOG_WINDOW_MS;
  const found = emptyCandidates();
  const alerted = readAlerted(p.alertedPath);
  const alertedBefore = JSON.stringify(alerted);
  pruneFailures(alerted, now); // before the scans, outside every file check: a key with no log is pruned too, and a pruned key is not refreshed by the row that re-arms it
  const broken = new Map<string, string>();
  const crash = (what: string, err: unknown) => {
    found.crashedRuns += 1;
    const message = String((err as Error).message ?? err);
    if (message.includes("\n")) (found.failureIds ??= []).push(failureDigest(`crash|${what}|${message}`));
    const line = `${what}: ${message.split("\n")[0]}`;
    found.details.push(line);
    broken.set(what, line);
  };

  const alerts = await mainCheck(now, alerted.main);
  found.mainAlerts = alerts.length;
  found.details.push(...alerts);
  takeUntold(alerted, found);
  found.mergeGap = await mergeGapCheck?.(now, alerted.main.mergeGapTold);

  const readErrors = new Map<string, string>();
  const livenessOn = !watchdogCheckOff("STEWARD_WATCHDOG_LIVENESS");
  const gates = livenessOn ? readOpenGates(p.openItemsPath) : undefined;
  if (gates?.error) readErrors.set("open-gates", `open-gates: ${gates.error}`);

  let ownerWaits: OwnerWaits | undefined;
  let liveStanding: string[] = [];
  // Only a completed scan can establish absence. Unknown threads keep their receipts, without escalating.
  let unresolved: Set<string> | undefined;
  let threads: { threadsRead: Set<string>; threadsWanted: Set<string> } | undefined;
  const ledgerSrc = await ledgerWorkstreamsSource(p.ledgerBin);
  let state: string | undefined = "";
  try {
    state = fs.readFileSync(p.stateFile, "utf8");
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "ENOENT") {
      state = undefined;
      readErrors.set("state-md", "coordinator: cannot read STATE.md");
    }
  }
  // gate-park records survive log rotation and deletion of the watchdog's deduplication cache.
  const file = path.join(path.dirname(LOG_PATH), "owner-holds.jsonl");
  let ownerHolds: Record<string, unknown>[] = [];
  try {
    if (fs.existsSync(file)) ownerHolds = readJsonlRows(file);
  } catch {
    readErrors.set("owner-holds", "owner holds: cannot read owner-holds.jsonl");
  }
  const holds = holdSnapshot(ledgerSrc.rows ?? [], state, now, alerted.holdAnchor, ownerHolds);
  // Prune all obsolete keys on a successful snapshot. A failed read cannot renew a hold.
  alerted.holdAnchor = state !== undefined && ledgerSrc.status !== "error" ? holds.anchors : { ...alerted.holdAnchor, ...holds.anchors };
  if (livenessOn && gates) {
    ownerWaits = await ledgerOpenOwnerRefs(p.ledgerBin, ledgerSrc);
    if (ledgerSrc.status === "ok") found.livenessSources += 1;
    found.sourceStatus = `ledger=${ledgerSrc.status}`;
    if (ledgerSrc.status === "error") readErrors.set("ledger", `ledger: ${ledgerSrc.detail}`);
    if (ledgerSrc.status === "ok") {
      const items = holds.items;
      found.livenessItems += items.length;
      try {
        // L6: the threads an open ask points at (a failed ask read adds nothing, so the scan still reads the rest).
        const asksRead = ownerWaits;
        if (asksRead.failed) readErrors.set("ledger-asks", "ledger-asks: the open asks or workstreams could not be read; the wait check ran without them");
        // L6: an item whose thread waits on an open gate's owner is waiting on the owner, not stalled. The gate's ownerThread joins the open asks.
        const askRefs = new Set<string>([...asksRead.refs, ...gates.owners]);
        // The Coordinator thread the notice goes to: the configured id keys the saved flag, and the delivery record names where the text landed.
        const coordinatorNow = readThreadId().threadId;
        const live = await ledgerLiveness(items, holds.heldItems, p, now, alerted, askRefs, coordinatorNow);
        liveStanding = live.open; // Only escalate flags this scan could verify.
        found.livenessFlagged = live.fresh.length;
        found.ledgerTimeouts = live.ledgerTimeouts;
        const freshWhy = new Map<string, string>();
        for (const id of live.fresh) {
          const kind = (alerted.liveness[id] ?? "").split("|")[0];
          const why = kind === "hold-expired" ? "its hold deadline has passed" : `no task or owner thread of its own is working or has logged in the last ${stallMinutes()} minutes`;
          freshWhy.set(id, why);
          (found.failureIds ??= []).push(failureDigest(`liveness|${id}|${alerted.liveness[id]}`));
          found.details.push(`liveness ${kind} ${id}: ${why}`);
          appendWorkflowLog("watchdog-liveness", kind, id, { action: "watchdog-liveness", item: id, reason: why, detectMinutes: stallMinutes(), scanUtc: new Date(now).toISOString() });
        }
        // Trust 2.2a liveness false alert: activity logged inside the stall window before this episode's flag means the item was not stalled. Once per episode (liveFalse), and before the cleared rows below drop the episode.
        const scanIso = new Date(now).toISOString();
        for (const id of live.early) {
          const episode = alerted.liveSince[id];
          if (episode === undefined || alerted.liveFalse[id] === episode) continue;
          alerted.liveFalse[id] = episode;
          appendWorkflowLog("watchdog-liveness", "false-alert", id, { action: "watchdog-liveness", item: id, reason: "activity logged before the alert, inside the stall window", detectMinutes: stallMinutes(), scanUtc: scanIso });
        }
        for (const id of live.cleared) {
          delete alerted.liveSince[id];
          delete alerted.mainEscalated[id];
          delete alerted.liveFalse[id];
          appendWorkflowLog("watchdog-liveness", "cleared", id, { action: "watchdog-liveness", item: id });
        }
        for (const { key, detail } of live.errors) readErrors.set(key, detail);
        threads = live;
        const nowIso = new Date(now).toISOString();
        for (const id of live.open) if (alerted.liveSince[id] === undefined) alerted.liveSince[id] = nowIso;
        // One Coordinator notice per scan for the new or changed flags, each named with its reason. Each was marked when attempted (ledgerLiveness), so an unchanged tick sends nothing.
        if (live.fresh.length > 0) {
          const lines = live.fresh.map((id) => `- ${id}: ${freshWhy.get(id) ?? ""}`);
          // Saved with the delivery record, so a scan that stops after that write does not tell the same flags again as a second first notice. A stop before it, during the send or its read-back, still does.
          const told = (saved: Alerted) => {
            for (const id of live.fresh) {
              saved.liveness[id] = alerted.liveness[id];
              saved.liveSince[id] = alerted.liveSince[id];
            }
          };
          const sent = await deliverNotice("liveness", coordinatorNow, `Watchdog liveness: ${live.fresh.length} new or changed flag(s).\n${lines.join("\n")}\nNothing was restarted, answered or sent to a busy owner.`, 1, { items: live.fresh, told });
          if (!sent.ok) noteLostNotice(found, "liveness", live.fresh);
        }
        if (!asksRead.failed && !gates.error) unresolved = new Set([...live.open, ...live.unknown]);
      } catch (err) {
        readErrors.set("liveness", `liveness: ${String((err as Error).message ?? err).split("\n")[0]}`);
      }
    }
  }

  // An error this scan could not check again still stands: only a good read of the same source clears it.
  const reread = (key: string): boolean => {
    if (key === "state-md" || key === "owner-holds") return true; // read even with the liveness check off
    if (key === "open-gates") return gates !== undefined;
    if (key === "ledger") return livenessOn && ledgerSrc.status === "ok";
    if (key === "ledger-asks") return ledgerSrc.status === "ok" && ownerWaits?.failed === false;
    if (key.startsWith("thread-read|") && threads?.threadsWanted.has(key)) return threads.threadsRead.has(key); // still wanted: only reading that thread clears it
    return unresolved !== undefined;
  };
  for (const [key, detail] of Object.entries(alerted.sourceErrors)) if (!readErrors.has(key) && !reread(key)) readErrors.set(key, detail);
  const freshErrors = raiseFaults(alerted.sourceErrors, readErrors, (key) => {
    if (key.startsWith("thread-read|")) (found.failureIds ??= []).push(failureDigest(`${key}|${readErrors.get(key)}`));
  });
  found.sourceErrors = freshErrors.length;
  found.ongoingSourceErrors = readErrors.size;
  found.details.push(...freshErrors.map((detail) => `source-error ${detail}`));
  // A source that cannot be read hides stuck work, so it is told, once like the row. The threads share one line.
  const isThread = (detail: string) => detail.startsWith("thread-read ");
  const unreadThreads = freshErrors.filter(isThread).map((detail) => detail.slice("thread-read ".length));
  found.stuck.push(...freshErrors.filter((detail) => !isThread(detail)).map((detail) => `the watchdog cannot read a source, so stuck work there is not seen: ${detail}`));
  if (unreadThreads.length > 0) {
    found.stuck.push(`the watchdog cannot read ${unreadThreads.length} owner thread${unreadThreads.length === 1 ? "" : "s"}, so a stall there is not seen: ${unreadThreads.join("; ")}`);
  }

  const unseen: string[] = [];
  // Check only earlier sends, once this scan knows which liveness flags still stand.
  if (!watchdogCheckOff("STEWARD_WATCHDOG_READBACK")) {
    try {
      await readbackPass(found, alerted.deliveries ?? [], unresolved, unseen);
    } catch (err) {
      crash("read-back", err);
    }
  }

  // Escalate unresolved liveness once after two hours, or when five stand together.
  const mainLive = alerted.mainEscalated;
  const total = liveStanding.length;
  if (total < 5) delete mainLive.__together;
  const together = total >= 5 && !mainLive.__together;
  const dueLive = liveStanding.filter((id) => mainLive[id] === undefined && (together || now - Date.parse(alerted.liveSince[id]) >= MAIN_ESCALATE_MS));
  if (dueLive.length) {
    const when = new Date(now).toISOString();
    const names = dueLive.map(id => `${id} (liveness)`);
    const why = together ? `${total} flags stand together` : "flags unresolved for two hours or more";
    const text = `Watchdog escalation: ${why}: ${names.join(", ")}. The Coordinator was told when each was first flagged. Nothing was restarted, answered or sent to a busy owner.`;
    for (const id of dueLive) mainLive[id] = when;
    if (together) mainLive.__together = when;
    await deliverNotice("main-escalation", MAIN_THREAD_ID, text, 1, { items: dueLive });
  }

  // 1. agent-check errors
  try {
    if (fs.existsSync(p.agentCheckLog)) {
      const r = scanJsonl(p.agentCheckLog, now - AGENT_CHECK_WINDOW_MS, (row) => row.outcome === "error" || row.outcome === "error-let-through", (row) => `agent-check ${row.action ?? "?"} ${row.rule ?? ""} ${row.outcome}`.replace(/\s+/g, " ").trim());
      // Below the threshold they are noise: counted and logged, not shown. At or above it, the first scan of an episode alerts; the scans after it, while the count stays at or above the threshold,
      // report 0 (the episode is already alerted); the key clears when the count falls back under it.
      if (r.count >= AGENT_CHECK_ERROR_THRESHOLD && alerted.agentCheck !== "") {
        found.agentCheckErrors = 0;
      } else {
        found.agentCheckErrors = r.count;
        if (r.count >= AGENT_CHECK_ERROR_THRESHOLD) {
          alerted.agentCheck = "active";
          (found.failureIds ??= []).push(failureDigest(`agent-check|${r.failureIds.sort().join("|")}`));
          found.details.push(`${r.count} agent-check errors, e.g. ${r.details[0]}`);
        }
      }
      if (r.count < AGENT_CHECK_ERROR_THRESHOLD) alerted.agentCheck = "";
    } else {
      alerted.agentCheck = ""; // no log, no episode: a missing or rotated-away file must not leave the flag set
    }
  } catch (err) {
    crash("cannot read agent-check.jsonl", err);
  }

  // Before the failures below are read, so a notice that is now known to be lost is counted by this scan.
  try {
    const unreadable = await settleQueuedRelays(now, p.t3Db, p.sqliteBin);
    if (unreadable) {
      crash("cannot read the relay's replies", new Error(unreadable.reason));
      found.relayUnreadable = unreadable.open;
    }
  } catch (err) {
    crash("cannot settle the queued relay notices", err);
  }

  // 2. Failures the workflows logged themselves.
  try {
    if (fs.existsSync(LOG_PATH)) {
      // The watchdog's own notice rows are left out: a notice it could not send must not become the next scan's alert, and that alert's notice another one, for ever.
      // The watchdog's own send and read-back rows are counted from the delivery records (sweepDeliveries, readbackPass), not here.
      const own = (row: Record<string, unknown>) => row.workflow === "watchdog-hourly" && (row.stage === "ask-owner" || row.action === "watchdog-delivery" || row.action === "watchdog-readback");
      const r = scanJsonl(
        LOG_PATH,
        cutoff,
        (row) => typeof row.outcome === "string" && isWorkflowFailureOutcome(row.outcome) && !own(row),
        (row) => {
          // Count a lost notice only when its workflow failure survives the same two-hour suppression.
          if (isLostNotice(row)) {
            found.notifyFailures++;
            const question = typeof row["ask"] === "string" ? `, question ${row["ask"]}` : "";
            found.stuck.push(`a notice was not delivered, so a run may be waiting unseen: ${row.workflow ?? "?"} run ${row.run ?? "?"}${question} (${row.outcome})`);
          }
          // The Coordinator's own clear keeps being skipped. This row exists only to say so.
          if (row.outcome === CLEAR_STALLED) found.stuck.push(`the Coordinator's scheduled clear is stuck: ${row.consecutiveSkips ?? "?"} skips in a row (last reason: ${row.reason ?? "?"})`);
          return `${row.workflow ?? "?"} ${row.stage ? row.stage + " " : ""}${row.outcome}`;
        },
        { alerted, prefix: "failure", repeatKey: failureKey },
      );
      found.workflowFailures = r.count;
      if (r.failureIds.length) (found.failureIds ??= []).push(...r.failureIds);
      found.details.push(...r.details);
    }
  } catch (err) {
    crash("cannot read workflows.jsonl", err);
  }

  // Reviews that are going in circles, from the review workflow's own rows in the action log.
  try {
    const log = path.join(path.dirname(LOG_PATH), "../coordinator/actions.jsonl");
    for (const row of fs.existsSync(log) ? readJsonlRows(log, ACTION_LOG_TAIL_BYTES) : []) {
      const at = Date.parse(String(row.ts));
      if (row.action !== "review" || row.stage !== "circles" || row.outcome !== "churn" || !(at >= cutoff)) continue;
      if (!firstSight(alerted, `circles|${row.run}`, at)) continue;
      found.churnAlerts += 1;
      noteStuck(found, `going in circles: ${row.repo}#${row.pr}, review round ${row.round}: ${row.reason}`);
    }
  } catch (err) {
    crash("cannot read actions.jsonl", err);
  }

  // 3. live T3 workflow runs: a failed run is stuck and counted here. A paused run is an open item (processOpenItems), not counted here. If the list itself cannot be had, that is a crash.
  try {
    const text = p.t3ListFile ? fs.readFileSync(p.t3ListFile, "utf8") : await runText(p.t3Bin, ["workflow", "list", "--json"], { timeout: 5_000 });
    newStuckRuns(stuckRuns(text), alerted, found);
  } catch (err) {
    crash("`t3 workflow list` failed", err);
  }

  // 4. the T3 server's own trace (and its rotated files), when there is one
  try {
    for (const file of traceFilesInWindow(p.tracePath, cutoff)) {
      for (const line of readLines(file)) {
        let row: unknown;
        try {
          row = JSON.parse(line);
        } catch {
          continue; // a half-written or foreign line has no time, so it cannot be placed in the window
        }
        if (!isTraceCrash(row) || !(traceTime(row) >= cutoff)) continue;
        const key = `trace|${traceTime(row)}|${String((row as Record<string, unknown>).name ?? "")}|${String((row as Record<string, unknown>).spanId ?? "")}`;
        if (!firstSight(alerted, key, traceTime(row))) continue;
        (found.failureIds ??= []).push(failureDigest(key));
        found.traceErrors += 1;
        if (found.traceErrors === 1) found.details.push(`server trace: ${String((row as Record<string, unknown>).name ?? "?")}`);
      }
    }
  } catch (err) {
    crash("cannot read server.trace.ndjson", err);
  }

  // 5. Plane work-item sync (github and ticktick): two failures in a row, or a log nobody writes any more
  try {
    scanPlaneSync(p.planeSyncLog, now, alerted, found);
  } catch (err) {
    crash("cannot read plane-sync.jsonl", err);
  }

  // 6. T3 links close to their expiry, read straight from `t3 environment list`
  try {
    await scanLinkExpiry(p, now, alerted, found);
  } catch (err) {
    crash("`t3 environment list` failed", err);
  }

  // 7. scheduled workflows that stopped waking
  try {
    scanMissedWakes(now, alerted, found);
  } catch (err) {
    crash("cannot check the scheduled wakes", err);
  }

  // 8. stalled threads and orphaned subagents in T3's own database (read-only)
  if (watchdogCheckOff("STEWARD_WATCHDOG_THREADS")) found.threadsInfo = "off";
  else found.threadsInfo = await scanThreads(p.t3Db, p.sqliteBin, alerted, found, holds.threads).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 9. the Kubernetes Discord stewards listed in agents.json
  if (watchdogCheckOff("STEWARD_WATCHDOG_K8S")) found.stewardsInfo = "off";
  else found.stewardsInfo = await scanStewards(p.opBin, p.kubectlBin, p.agentsRegister, alerted, found, now).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 10. quiet threads (model-free: the judge step asks the model about the new ones)
  await collectQuiet(now, p.t3Db, p.sqliteBin, p.ledgerBin, alerted, found, ownerWaits, holds.threads).catch((err) => {
    found.quietInfo = `failed: ${String((err as Error).message ?? err).split("\n")[0].slice(0, 160)}`;
  });

  // Every check has run by now, so one that is not in `broken` works. A broken one stays a candidate on every scan and is told once.
  found.stuck.push(...raiseFaults(alerted.crashes, broken).map((line) => `a watchdog check does not work: ${line}`));

  pruneRows(alerted, cutoff);
  // Each failed send and each cut notice made since the last scan is counted once here (sweepDeliveries writes the count into the file first).
  const swept = sweepDeliveries(p.alertedPath);
  scanActive = false; // sends after this point are counted on their own log rows, not by a scan
  found.notifyFailures += swept.notify;
  found.cardNoticeFailures += swept.card;
  scanNoticeCuts += swept.cut;
  const problem = saveScan(p.alertedPath, alerted, alertedBefore, found, unseen);
  if (problem) found.details.push(`could not save ${path.basename(p.alertedPath)} (alerts may repeat): ${problem}`);
  // A reported thread that left the list: one row, after the drop is saved, so a thread leaves once (and the row is never written twice if the save fails and the drop repeats).
  if (!problem) for (const l of found.quietLeft) appendWorkflowLog("watchdog-hourly", "left", `${l.reason}`, { action: "watchdog-quiet", threadId: l.threadId, msgId: l.msgId, reason: l.reason });
  await logPlaneCopies();
  return found;
}

// How many sessions still have their own copy of the Plane tools, and the memory of the shared one (docs/plane-shared.md). One row a scan, only on a computer that has the shared copy's command.
// It only measures: a failed measurement is on the row and never a candidate.
async function logPlaneCopies(): Promise<void> {
  const bin = path.join(os.homedir(), ".local/bin/plane-shared");
  if (!fs.existsSync(bin)) return;
  const row = await runText(bin, ["measure"], { timeout: 10_000 }).then((text) => JSON.parse(text)).catch((err) => ({ reason: String((err as Error).message ?? err).split("\n")[0] }));
  appendWorkflowLog("watchdog-hourly", row.reason ? "unavailable" : "ok", row.reason ?? "", { action: "plane-copies", ...row });
}

// A manual proof run (`t3 workflow start --key <new key> --input '{"proof":{"t3Db":"...","alertedPath":"..."}}' watchdog-hourly`): only the thread check, against a scratch database and its own dedupe file under the
// temp folder, so the real alerted file is untouched and triage is never called. Both paths must sit under the temp folder.
const underTmp = (file: string): boolean => {
  const root = path.resolve(os.tmpdir()) + path.sep;
  return path.resolve(file).startsWith(root);
};
async function scanThreadsProof(proof: { t3Db: string; alertedPath: string }, now: number, p: ReturnType<typeof watchdogPaths>): Promise<Candidates> {
  const found = emptyCandidates();
  if (!underTmp(proof.t3Db) || !underTmp(proof.alertedPath)) {
    found.threadsInfo = `refused: proof paths must be under ${os.tmpdir()}`;
    return found;
  }
  const alerted = readAlerted(proof.alertedPath);
  found.threadsInfo = await scanThreads(proof.t3Db, p.sqliteBin, alerted, found).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);
  // The quiet collector runs on the scratch database too; its drops stay in the proof alerted file and write no `left` rows.
  await collectQuiet(now, proof.t3Db, p.sqliteBin, p.ledgerBin, alerted, found).catch((err) => {
    found.quietInfo = `failed: ${String((err as Error).message ?? err).split("\n")[0].slice(0, 160)}`;
  });
  const problem = writeAlerted(proof.alertedPath, alerted);
  if (problem) found.details.push(`could not save the proof alerted file: ${problem}`);
  return found;
}

// The title and the count come from the same list. Diagnostics and suppressed events never enter it.
function firedSignals(c: Candidates): [number, string][] {
  const main = c.details.slice(0, c.mainAlerts).filter(line => line.trim());
  const counts: [number, string, string?][] = [
    [c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0, "agent-check error in the last hour", "agent-check errors in the last hour"],
    [c.livenessFlagged, "new or changed liveness flag"],
    [c.sourceErrors, "source error"],
    [c.readbackFailures - c.cardReadbackFailures, "unconfirmed delivery", "unconfirmed deliveries"],
    [c.workflowFailures, "workflow failure"],
    [c.crashedRuns, "crashed run"],
    [c.traceErrors, "server trace error"],
    [c.planeSyncFailures, "plane-sync source failing twice in a row", "plane-sync sources failing twice in a row"],
    [c.planeSyncStale, "stale plane-sync log"],
    [c.linksExpiring, "T3 link within 5 days of expiry", "T3 links within 5 days of expiry"],
    [c.missedWakes, "missed scheduled wake"],
    [c.churnAlerts, "review going in circles", "reviews going in circles"],
    [c.incompleteApprovals, "incomplete schedule approval"],
    [c.stalledThreads, "stalled T3 thread"],
    [c.threadCheckFailures, "T3 thread check failure"],
    [c.orphanSubagents, "orphaned subagent"],
    [c.stewardFaults, "Kubernetes steward fault"],
    [c.carriedOver ?? 0, "line that a stopped scan did not tell", "lines that a stopped scan did not tell"],
  ];
  const signals: [number, string][] = [];
  if (main.length) signals.push([main.length, main.join(", ")]);
  for (const [count, singular, plural = singular + "s"] of counts) {
    if (count > 0) signals.push([count, `${count} ${count === 1 ? singular : plural}`]);
  }
  return signals;
}

function candidateCountOf(c: Candidates): number {
  return firedSignals(c).reduce((total, [count]) => total + count, 0);
}

function summarizeCandidates(c: Candidates): string {
  const parts = firedSignals(c).map(([, summary]) => summary);
  return parts.length ? `${parts.join(", ")} in the latest watchdog scan` : "";
}

// Asks the triage helper (a small decision-model call) what the signals mean. Any failure is a result, never a throw, and never reads as healthy.
async function runTriage(c: Candidates): Promise<{ ok: boolean; severity: string; summary: string; action: string; detail: string }> {
  const failed = (detail: string) => ({ ok: false, severity: "", summary: "", action: "", detail: detail.slice(0, 240) });
  try {
    const { triageBin } = commonPaths();
    // Only the counters understood by agent-check triage belong in its input.
    const { agentCheckErrors, workflowFailures, crashedRuns, traceErrors, planeSyncFailures, planeSyncStale,
      linksExpiring, missedWakes, churnAlerts, incompleteApprovals, stalledThreads, threadCheckFailures, orphanSubagents, stewardFaults } = c;
    const forTriage = { agentCheckErrors, workflowFailures, crashedRuns, traceErrors, planeSyncFailures, planeSyncStale,
      linksExpiring, missedWakes, churnAlerts, incompleteApprovals, stalledThreads, threadCheckFailures, orphanSubagents, stewardFaults };
    const out = await runText(triageBin, ["triage"], { input: JSON.stringify({ ...forTriage, details: c.details.slice(0, MAX_DETAIL_LINES) }), timeout: 30_000 });
    const verdict = JSON.parse(out);
    if (!TRIAGE_SEVERITIES.includes(verdict?.severity) || !TRIAGE_ACTIONS.includes(verdict?.recommended_action) || typeof verdict?.summary !== "string" || !verdict.summary.trim()) {
      return failed("triage returned an unusable verdict");
    }
    return { ok: true, severity: verdict.severity, summary: summarizeCandidates(c), action: verdict.recommended_action, detail: "" };
  } catch (err) {
    return failed(`triage failed: ${String((err as Error).message ?? err).split("\n")[0]}`);
  }
}

export function noticeCuts(): number { return scanNoticeCuts; }
export { candidateCountOf, threadLiveState, scanCandidates, scanThreadsProof, judgeQuiet, quietSteps, quietStepOf, watchdogNow, watchdogPaths, deliverNotice, pendingAsks, trackGatesNow, scanOwnIncompleteApproval, summarizeCandidates, runTriage };
