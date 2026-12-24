import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { runCommand as runIntentCommand } from "../agent_check/intent-check.ts";
import type { RelayRead } from "./ask-owner.ts";
import { appendWorkflowRow, deliverToThread, isRelayTarget, readThreadId, relayReplyProblem, relayReplySql, sqlQuote, sqliteBin, t3DbPath } from "./ask-owner.ts";
import { trackGates } from "./stalled-items.ts";
import { loadK8sStewards, stewardState } from "./k8s-stewards.ts";
import type { K8sStewardSpec, StewardState } from "./k8s-stewards.ts";
import { approvalsPath, scheduleApproval, scheduleApprovalNow, stewardHostname, readWatchdogEnv as watchdogEnvFile, isEnvSwitchOff as watchdogCheckOff } from "./schedule-approval.ts";
import { LOG_PATH, DAY_MS, DAILY_SLACK_MS, appendWorkflowLog, checkPath, runCommandResult, lastLineOf, readLines, rowTime } from "./scheduled-runtime.ts";

// ---- watchdog-hourly: crash-aware, deterministic scan (F1.3) ----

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

export interface Candidates {
  // One line per fault on main: a red main, a main that cannot be read, a merge with no record.
  main: string[];
  agentCheckErrors: number;
  workflowFailures: number;
  crashedRuns: number;
  // Not part of the candidate count (they are already in workflowFailures): a notice that could not be delivered, or a run with no Coordinator thread to tell. Each is a line in `stuck`.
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
  // The failed reads in a row (scan row only, never journaled).
  threadCheckStreak: number;
  orphanSubagents: number;
  stewardFaults: number;
  threadsInfo: string;
  stewardsInfo: string;
  // Quiet threads (see collectQuiet). Never part of the candidate count: `quietInfo` is the scan row's line, `quietThreads` every selected thread, `quietToJudge` the ones judged this tick,
  // `quietItems` their ids (what the judge step reads), `quietLeft` the reported threads that left the selection this tick (written as rows after the alerted file is saved).
  quietInfo: string;
  quietThreads: number;
  quietToJudge: number;
  quietItems: QuietItem[];
  quietLeft: QuietLeft[];
  // New read errors only. One that lasts is told once and counted in ongoingSourceErrors until a good read clears it.
  sourceErrors: number;
  ongoingSourceErrors?: number;
  // This scan reports that the relay's replies cannot be read (counted in crashedRuns): the notices that were open then. See RELAY_READ_TRIES for when it stops another report.
  relayUnreadable?: string[];
  details: string[];
  // The lines that name one thing that stopped, or is about to, and that nothing else reports: a stalled thread, an orphaned subagent, a missed wake, a refused schedule, a steward that is down,
  // a board sync that stopped, a T3 link about to expire, a notice nobody got, a failed T3 run, a check or a source of this watchdog that does not work. Each is new in this scan, or left over from one that did not tell it (see Untold).
  stuck: string[];
  // The `stuck` lines that an earlier scan found and nobody was told, because that scan stopped or its message was not sent (see Untold).
  carriedOver?: number;
  // A new gap between merges (see mergeGapLine). Not a candidate: nothing stopped.
  mergeGap?: MergeGap;
}

// The watchdog tells the Coordinator when this many pull requests are open and not drafts, and nothing has merged for this many hours. Both settings are here.
const MERGE_GAP = { hours: 3, openPullRequests: 3 };
const CIRCLES_FIRST_ROUND = 5;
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
  return { main: [], sourceErrors: 0, agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, churnAlerts: 0, incompleteApprovals: 0, stalledThreads: 0, threadCheckFailures: 0, threadCheckStreak: 0, orphanSubagents: 0, stewardFaults: 0, threadsInfo: "", stewardsInfo: "", quietInfo: "", quietThreads: 0, quietToJudge: 0, quietItems: [], quietLeft: [], details: [], stuck: [] };
}

function noteStuck(found: Candidates, ...lines: string[]): void {
  found.details.push(...lines);
  found.stuck.push(...lines);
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

// Every path and command can be replaced by an env var, so tests run the whole watchdog without the real T3 server or trace.
// The public Main thread id, the same value as MAIN_THREAD_ID in decision.ts. test_watchdog_tells.py fails if the two differ.
const MAIN_THREAD_ID = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf";
export { MAIN_THREAD_ID };
function watchdogPaths(defaultState: string) {
  return {
    ...commonPaths(),
    stateFile: process.env.COORDINATOR_STATE_FILE || defaultState,
  };
}

function commonPaths() {
  return {
    agentCheckLog: path.join(path.dirname(LOG_PATH), "agent-check.jsonl"),
    t3Bin: process.env.WATCHDOG_T3_BIN || path.join(os.homedir(), ".local/bin/t3"),
    t3ListFile: process.env.WATCHDOG_T3_LIST_FILE || "",
    tracePath: process.env.WATCHDOG_TRACE_PATH || path.join(os.homedir(), ".t3/userdata/logs/server.trace.ndjson"),
    quietBin: process.env.WATCHDOG_QUIET_BIN || path.join(os.homedir(), ".local/bin/agent-check"),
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
// "failed" counts. "paused" does not: a paused run is an open item (stalled-items.ts), told to its owner first and then to the Coordinator. "waiting" does not: a run blocked on an ask shows as `waiting` with the
// ask's name as its `detail` (read from `t3 workflow list --json`), and counting it would raise a new alert on every scan while any card sat unanswered. A `paused` run whose `detail` names an ask this workflow's
// wrapper notified and nobody has answered is the same expected wait (`pending`, see pendingAsks), and processOpenItems leaves it out too.
interface RunRow {
  id: string;
  status: string;
  name: string;
  detail: string;
  pauses: string; // T3's count of pauses of this run: a run that resumes and pauses again has a higher one
  startedAt: number; // ms, NaN when the list does not say
  scheduled: boolean; // its schedule started it, no person or agent
}
function parseRuns(text: string): RunRow[] {
  const rows: RunRow[] = [];
  const trimmed = text.trim();
  if (trimmed.startsWith("[")) {
    const parsed = JSON.parse(trimmed);
    if (!Array.isArray(parsed)) throw new Error("`t3 workflow list --json` did not return an array");
    for (const run of parsed) {
      if (!run || typeof run !== "object") continue;
      rows.push({ id: String(run.id ?? run.runId ?? ""), status: String(run.status ?? ""), name: String(run.workflow ?? run.name ?? "?"), detail: typeof run.detail === "string" ? run.detail : "", pauses: String(run.pauses ?? ""), startedAt: Date.parse(String(run.startedAt ?? "")), scheduled: String(run.title ?? "").startsWith(`${run.workflow} trigger:${run.workflow}/`) });
    }
  } else if (trimmed && trimmed.startsWith("{")) {
    throw new Error("`t3 workflow list --json` did not return an array");
  } else {
    for (const line of text.split("\n")) {
      const [id, status, name] = line.trim().split(/\s+/);
      if (id) rows.push({ id, status: status ?? "", name: name ?? "?", detail: "", pauses: "", startedAt: NaN, scheduled: false });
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
      else if (row.outcome === "ask-answered" || row.outcome === "ask-timeout") pending.set(key, Math.max(0, (pending.get(key) ?? 0) - 1));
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

// A run whose notice or report went to nobody.
const isLostNotice = (row: Record<string, unknown>): boolean => row.outcome === "notify-thread-failed" || row.outcome === "deliver-failed" || (row.stage === "ask-owner" && row.outcome === "notify-failed");
const CLEAR_STALLED = "coordinator-clear-stalled-failed";
// caller_limits.py writes such a row at every call it has no answer for. Its detail never changes, so the rows are one failure and told once.
const RECORD_UNREADABLE = "record-read-failed";
// What makes two failure rows the same failure: workflow, stage, outcome and detail, with no time and no run. A row with no detail therefore matches every run of that workflow with the same stage and outcome.
// Two kinds are told to the Coordinator and have a name that lasts, so their detail (an error text, a count) is left out: a lost notice is its run and question, since each run waits on its own; a stuck clear is one thing.
export function failureKey(row: Record<string, unknown>): string {
  const what = isLostNotice(row) ? `${row.run ?? ""}|${row["ask"] ?? ""}` : row.outcome === CLEAR_STALLED ? "" : row.detail ?? "";
  return `${row.workflow ?? ""}|${row.stage ?? ""}|${row.outcome ?? ""}|${what}`;
}
// With `once`, a row already counted by an earlier scan (its key is in `alerted.rows`) is skipped, so the overlap between two scans does not count it twice.
function scanJsonl(file: string, cutoff: number, isCandidate: (row: Record<string, unknown>) => boolean, describe: (row: Record<string, unknown>) => string, once?: { alerted: Alerted; prefix: string; repeatKey?: (row: Record<string, unknown>) => string }): { count: number; details: string[] } {
  let count = 0;
  const details: string[] = [];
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
        const key = `${once.prefix}|${once.repeatKey(row)}`;
        const seen = once.alerted.failures[key];
        once.alerted.failures[key] = String(seen === undefined ? rowTime(row) : Math.max(Number(seen) || 0, rowTime(row)));
        if (seen !== undefined) continue; // the same failure as one already alerted: refreshed, not counted
      }
      count += 1;
      details.push(describe(row));
    }
  }
  return { count, details };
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

// Lines a scan found that the Coordinator does not have yet. The marks in Alerted are saved before anything is sent, so a scan that stops in between, or whose message is not sent, would leave them told to nobody.
// They are saved in the same write as the marks (saveScan), the next scan takes them again (takeUntold), and they go once a message with them was sent (markTold), also when another scan saves in between.
// `marker` ends the message about these lines and stays the same until it was sent. So a message T3 took without saying so in time is found in T3's own record at the next scan (deliverToThread), and is not sent twice, unless a new line has joined it since.
interface Untold {
  main: string[];
  stuck: string[];
  marker: string;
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
  // Hold id -> first seen in ms.
  // released:state:<id> -> last observed release in ms, retained across later parks.
  holdAnchor: Record<string, string>;
  untold: Untold;
  // The allowance warning (allowance-warning.ts): when it last read, in ms, and the warnings already sent. Optional, so a state file from before it still loads.
  allowances?: AllowanceState;
}
export interface AllowanceState { checkedAt: number; marks: Record<string, unknown> }

function readAlerted(file: string): Alerted {
  const empty: Alerted = { sourceErrors: {}, crashes: {}, main: {}, holdAnchor: {}, plane: {}, planeStale: "", wake: {}, link: {}, seen: {}, approval: {}, runs: {}, rows: {}, agentCheck: "", threads: {}, threadFailStreak: 0, orphans: {}, stewards: {}, failures: {}, quiet: {}, quietTries: {}, untold: { main: [], stuck: [], marker: "" } };
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return empty;
    const map = (v: unknown): Record<string, string> => {
      const out: Record<string, string> = {};
      if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
      return out;
    };
    const lines = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);
    // A state file from before 2026-12-24 can hold untold lines under `lostNotices` too. Only the keys named here are kept, so what an older version saved beside them drops out.
    const untold = { main: lines(raw.untold?.main), stuck: [...lines(raw.untold?.stuck), ...lines(raw.untold?.lostNotices)], marker: typeof raw.untold?.marker === "string" ? raw.untold.marker : "" };
    return { ...(raw.allowances ? { allowances: raw.allowances } : {}), untold, sourceErrors: map(raw.sourceErrors), crashes: map(raw.crashes), main: map(raw.main), holdAnchor: map(raw.holdAnchor), plane: map(raw.plane), planeStale: typeof raw.planeStale === "string" ? raw.planeStale : "", wake: map(raw.wake), link: map(raw.link), seen: map(raw.seen), approval: map(raw.approval), runs: map(raw.runs), rows: map(raw.rows), agentCheck: typeof raw.agentCheck === "string" ? raw.agentCheck : "", threads: map(raw.threads), threadFailStreak: Number.isInteger(raw.threadFailStreak) && raw.threadFailStreak >= 0 ? raw.threadFailStreak : 0, orphans: map(raw.orphans), stewards: map(raw.stewards), failures: map(raw.failures), quiet: quietMap(raw.quiet), quietTries: triesMap(raw.quietTries) };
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

export function readAllowanceState(): AllowanceState {
  const { checkedAt, marks } = readAlerted(commonPaths().alertedPath).allowances ?? {};
  return { checkedAt: Number(checkedAt) || 0, marks: marks !== null && typeof marks === "object" ? marks : {} };
}
export function saveAllowanceState(state: AllowanceState): void {
  updateAlerted((saved) => { saved.allowances = state; });
}

// Reads the state file, changes it and writes it back.
function updateAlerted(change: (saved: Alerted) => void): void {
  const file = commonPaths().alertedPath;
  const saved = readAlerted(file);
  change(saved);
  writeAlerted(file, saved);
}

function takeUntold(alerted: Alerted, found: Candidates): void {
  found.main.push(...alerted.untold.main);
  noteStuck(found, ...alerted.untold.stuck);
  found.carriedOver = alerted.untold.stuck.length;
}

// The Coordinator has these lines. What is left was found by another scan and gets a marker of its own.
export function markTold(saved: Alerted, told: { main: string[]; stuck: string[] }): void {
  for (const key of ["main", "stuck"] as const) saved.untold[key] = saved.untold[key].filter((line) => !told[key].includes(line));
  saved.untold.marker = "";
}
// The Coordinator has the line, so this gap is not told again. Set only by a send that worked: a failed one is tried again at the next scan.
export function markMergeGapTold(saved: Alerted, gap: MergeGap): void {
  saved.main.mergeGapTold = gap.lastMerge;
}

// The one message about everything a scan found that needs somebody: what is wrong, what it needs, then every other line whole. A red main has more than one line: its first is what is wrong.
export function faultNotice(main: string[], stuck: string[]): string {
  const [first = "", ...rest] = [...main, ...stuck];
  const [wrong, ...more] = first.split("\n");
  const needs = [
    ...(main.length > 0 ? ["look at main before the next merge: fix or revert what broke it, or find out why it has no record or cannot be read"] : []),
    ...(stuck.length > 0 ? ["fix, restart or end what stopped"] : []),
  ];
  return [`Watchdog: ${wrong}`, `What it needs: ${needs.join("; ")}. The watchdog changed nothing.`, ...more, ...rest.map((line) => `- ${line}`)].join("\n");
}

// Sends that message. Its lines go from the state file only when it was delivered, so any other end leaves them for the next scan.
async function tellCoordinator(main: string[], stuck: string[], gap?: MergeGap): Promise<boolean> {
  const all = gap ? [...stuck, gap.line] : stuck;
  const sent = await deliverNotice("stuck-work", readThreadId().threadId, faultNotice(main, all), {
    items: [...main, ...all],
    marker: readAlerted(commonPaths().alertedPath).untold.marker,
    told: (saved) => {
      markTold(saved, { main, stuck });
      if (gap) markMergeGapTold(saved, gap);
    },
  });
  return sent.ok;
}

// The scan's last write. The lines that another scan added since this one started (`before`) are kept: nobody else holds them if that scan stopped.
function saveScan(file: string, alerted: Alerted, before: string, found: Candidates): string {
  const start = (JSON.parse(before) as Alerted).untold; // `found` already has the lines this scan started with
  const { untold: saved } = readAlerted(file);
  const all = (key: "main" | "stuck") => [...new Set([...found[key], ...saved[key].filter((line) => !start[key].includes(line))])];
  const [main, stuck] = [all("main"), all("stuck")];
  alerted.untold = { main, stuck, marker: main.length + stuck.length > 0 ? saved.marker || newMarker("stuck-work") : "" };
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
  const periods = new Map<string, { everyMs?: number; dailyMs: number; dailyAt?: string }>();
  for (const entry of raw.split(/^  (?=[\w-]+:\s*$)/m)) {
    const name = /^([\w-]+):/.exec(entry)?.[1];
    if (!name || name === "watchdog-hourly" || !/^    kind: t3-workflow\s*$/m.test(entry)) continue;
    const interval = /^    schedule:\s*["']?every (\d+) (minutes|hours)\b/m.exec(entry);
    const everyMs = interval ? Number(interval[1]) * (interval[2] === "hours" ? 3_600_000 : 60_000) : undefined;
    const dailyAt = /^    schedule:\s*["']?daily (\d\d:\d\d)["']?\s*$/m.exec(entry)?.[1];
    periods.set(name, { everyMs, dailyMs: DAY_MS, dailyAt });
  }
  return periods;
}

// A daily schedule that shows no sign of life this long after its time was missed. The scan comes every 10 minutes, so it is told within the hour. (T3 skips a daily run it cannot start within 10 minutes.)
const DAILY_LATE_MS = 40 * 60_000;
// The last time the clock of this computer showed `HH:MM`, at or before `at`. T3 counts `daily` by the same clock.
export function lastDue(at: number, time: string): number {
  const [hour, minute] = time.split(":").map(Number);
  const due = new Date(at);
  due.setHours(hour, minute, 0, 0);
  if (due.getTime() > at) due.setDate(due.getDate() - 1);
  return due.getTime();
}
// When the newest run that each workflow's schedule started did so. T3 titles such a run `<name> trigger:<name>/daily:17:30:all:<time>`; one started by hand has the key it was given there, and says nothing about
// the schedule (a try-out writes no row and sends nothing). A run that T3 skipped is not in the list.
function newestStarts(rows: RunRow[]): Map<string, number> {
  const starts = new Map<string, number>();
  for (const { name, startedAt, scheduled } of rows) if (scheduled && startedAt > (starts.get(name) ?? 0)) starts.set(name, startedAt);
  return starts;
}

// "Any missed steward wake". Every schedule this host has approved and enabled (the approvals file says how often each fires) must show a sign of life: a row in workflows.jsonl or, for a daily one, a run that its schedule started
// (`starts`; the audit can run two hours before it writes its row). A daily one is missed 40 minutes after its time. When T3's list could not be read (`starts` undefined) it is missed 26 hours after its last row.
// An `every` one is missed 1.5 periods after its last row. A weekday- or interval-gated steward logs a skip row every day, so its period is one day. A workflow with no row at all counts from
// the first scan that saw it approved. A miss counts once per last row (so one miss is one alert) and clears when the workflow logs again.
function scanMissedWakes(now: number, alerted: Alerted, found: Candidates, starts?: Map<string, number>): void {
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
  for (const name of Object.keys(alerted.seen)) {
    if (names.includes(name)) continue;
    delete alerted.seen[name];
    delete alerted.wake[name];
  }
  for (const name of names) {
    const period = periods.get(name)!;
    const limit = period.everyMs ? Math.round(period.everyMs * 1.5) : period.dailyMs + DAILY_SLACK_MS;
    const lastAt = last[name];
    if (lastAt === undefined) alerted.seen[name] ??= new Date(now).toISOString();
    const since = lastAt ?? Date.parse(alerted.seen[name]);
    const key = lastAt === undefined ? "never" : new Date(lastAt).toISOString();
    let missed = now - since > limit;
    if (period.dailyAt && starts) {
      const due = lastDue(now - DAILY_LATE_MS, period.dailyAt);
      // A start counts only while the day before has a row: a schedule that starts every day and never logs is told on the second day.
      const started = since >= lastDue(due - 1, period.dailyAt) ? (starts.get(name) ?? 0) : 0;
      missed = Math.max(since, started) < due;
    }
    if (!missed) {
      // The same last row as the miss that was told: a run is going, or the list could not be read. That miss is not over.
      if (alerted.wake[name] !== key) delete alerted.wake[name];
      if (lastAt !== undefined) delete alerted.seen[name];
      continue;
    }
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
function scanOwnIncompleteApproval(): Candidates {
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
  const problem = saveScan(file, alerted, before, found);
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
export function raiseFaults(map: Record<string, string>, current: Map<string, string>): string[] {
  for (const key of Object.keys(map)) if (!current.has(key)) delete map[key];
  const fresh: string[] = [];
  for (const [key, detail] of current) {
    if (map[key] !== undefined) continue;
    map[key] = detail;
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
// scans) is reported as a fault of the watchdog itself. The scan row then names the open notices in `relayUnreadable`.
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
    const stalledFresh = raiseFaults(alerted.threads, stalledNow); // `unavailable` is not in `stalledNow`, so a good read re-arms it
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
// fixed at 240, 720 and 1440 minutes. (One number read by the same helper as WATCHDOG_STALL_MINUTES is simpler than a list setting.)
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
const QUIET_LATER_STEPS = [240, 720, 1440];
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

const REAL_MESSAGE_SQL = (a: string) => `${a}.streaming = 0 AND json_type(${a}.payload_json,'$.notification') IS NULL AND json_type(${a}.payload_json,'$.delegatedCompletion') IS NULL AND json_type(${a}.payload_json,'$.idleCompaction') IS NULL AND COALESCE(json_extract(${a}.payload_json,'$.text'),'') <> ''`;
const NEWEST_REAL_MESSAGE_SQL = `(SELECT m2.rowid FROM orchestration_v2_projection_messages m2 WHERE m2.thread_id = t.thread_id AND ${REAL_MESSAGE_SQL("m2")} ORDER BY m2.created_at DESC, m2.message_id DESC LIMIT 1)`;
// The thread's facts as of its newest real message (not a notification, not a child's delegated result, not T3's own note when it shortens an idle chat, not streaming, with text). An open PR is one whose snapshot says `open`: no snapshot, or a null state, is not open.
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

const stripT3Prefix = (v: unknown): string => (typeof v === "string" ? v.trim().replace(/^t3:/, "") : "");

// The collector. Read-only against the database; it changes only the in-memory `alerted` it is given (the caller saves it). Off, or a failed query, changes nothing.
// Order, fixed: select, compute each thread's step, forget the entries whose thread left or has a new message, drop the ones already judged at this key, drop the ones waiting to retry, sort longest-quiet first, then cap at 20 (so judged and failing threads never fill the slots).
async function collectQuiet(now: number, dbPath: string, sqliteBin: string, alerted: Alerted, found: Candidates, held = new Set<string>()): Promise<void> {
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
  found.quietLeft = [...newMessage, ...(gone.length > 0 ? await quietLeftReasons(bin, dbPath, gone) : [])];
  const fresh = [...selected.values()].filter((i) => alerted.quiet[i.threadId]?.key !== `${i.msgId}|${i.step}`);
  const ready = fresh.filter((i) => (alerted.quietTries[i.threadId]?.retryAfter ?? 0) <= now);
  ready.sort((a, b) => b.quietMinutes - a.quietMinutes);
  found.quietItems = ready.slice(0, QUIET_BATCH_MAX);
  found.quietThreads = selected.size;
  found.quietToJudge = found.quietItems.length;
  const waiting = fresh.length - ready.length;
  found.quietInfo = `ok: ${selected.size} quiet, ${ready.length} new to judge (first step ${first} min)${ready.length > QUIET_BATCH_MAX ? `, judging ${QUIET_BATCH_MAX} of ${ready.length}` : ""}${waiting > 0 ? `, ${waiting} waiting to retry` : ""}`;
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
// A park starts when its reference appears in a parked list or section.
// Moving the reference elsewhere ends the episode, even if its owner record remains on disk.
export function holdSnapshot(state: string | undefined, now: number, prior: Record<string, string>, ownerHolds: Record<string, unknown>[] = []) {
  const threads = new Set<string>();
  const anchors: Record<string, string> = {};
  const parked = new Map<string, boolean>();
  const stateOwner = new Set<string>();
  for (const hold of ownerHolds) {
    if (hold.owner_hold !== true || hold.id != null) continue; // a record with an id was for a ledger park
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
  for (const [id, byOwner] of parked) {
    const key = `state:${id}`;
    // Older records stored an evidence hash before the timestamp.
    const saved = Number(prior[key]?.split("|").pop());
    const anchor = Math.min(Number.isFinite(saved) ? saved : now, now);
    anchors[key] = String(anchor);
    if (byOwner || stateOwner.has(key) || now < anchor + HOLD_CAP_MS) threads.add(id);
  }
  for (const [key, value] of Object.entries(prior)) {
    if (key.startsWith("released:state:")) anchors[key] ??= value;
    if (state !== undefined && key.startsWith("state:") && !(key in anchors)) anchors["released:" + key] = String(now);
  }
  return { threads, anchors };
}

// The tracked gates and decisions (open-items.json). A missing file means none is open. A file that is there but cannot be read is an error, never "none open".
function openItemsError(file: string): string {
  const isMap = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === "object" && !Array.isArray(value);
  let data: unknown;
  try {
    data = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    // A parse error can include part of the input. Keep it out of notices.
    const missing = (err as { code?: unknown })?.code === "ENOENT";
    return missing ? "" : err instanceof SyntaxError ? "invalid JSON" : "cannot read open items";
  }
  if (!isMap(data) || !isMap(data.items)) return "expected an items map";
  const valid = (v: unknown): boolean => isMap(v) && typeof v.kind === "string" && v.kind.trim() !== "" &&
    (v.ownerThread == null || typeof v.ownerThread === "string") &&
    (v.kind !== "gate" || v.runId == null || typeof v.runId === "string");
  return Object.values(data.items).every(valid) ? "" : "invalid open item";
}

// One path for every watchdog notice (Trust 2.2a): sent whole with a unique marker, and each send is logged.
const newMarker = (kind: string): string => `wd-${kind}-${watchdogNow().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;

// `ok` only when T3 confirmed the send or T3's own record shows the message (deliverToThread). `extra.items` names the things the notice is about, for the log row.
// `extra.marker` is the marker of an earlier try at the same text. `extra.told` changes the state file once the notice was delivered.
async function deliverNotice(kind: string, dest: string, text: string, extra: { items?: string[]; marker?: string; told?: (saved: Alerted) => void } = {}): Promise<{ ok: boolean; detail: string; route: "relay" | "direct" }> {
  const marker = extra.marker || newMarker(kind);
  const route = isRelayTarget(dest) ? "relay" : "direct";
  const { state, detail } = dest === "" ? { state: "absent", detail: "no Coordinator thread id; the notice was not sent" } : await deliverToThread(runIntentCommand, dest, `${text}\n\n[${marker}]`);
  const ok = state === "delivered";
  if (ok && extra.told) updateAlerted(extra.told);
  // `state` tells a send that failed ("absent") from one that may still arrive ("unknown").
  appendWorkflowLog("watchdog-hourly", ok ? "sent" : "not-sent", `${kind} ${detail}`.trim().slice(0, 240), { action: "watchdog-delivery", kind, marker, route, state, destination: dest, items: extra.items ?? [], notifyFailures: ok ? 0 : 1 });
  return { ok, detail, route };
}

type MainCheck = (now: number, state: Record<string, string>) => Promise<string[]>;
type MergeGapCheck = (now: number, told?: string) => Promise<MergeGap | undefined>;
async function scanCandidates(now: number, p: ReturnType<typeof watchdogPaths>, mainCheck: MainCheck, mergeGapCheck?: MergeGapCheck): Promise<Candidates> {
  const cutoff = now - WATCHDOG_WINDOW_MS;
  const found = emptyCandidates();
  const alerted = readAlerted(p.alertedPath);
  const alertedBefore = JSON.stringify(alerted);
  pruneFailures(alerted, now); // before the scans, outside every file check: a key with no log is pruned too, and a pruned key is not refreshed by the row that re-arms it
  const broken = new Map<string, string>();
  const crash = (what: string, err: unknown) => {
    found.crashedRuns += 1;
    const line = `${what}: ${String((err as Error).message ?? err).split("\n")[0]}`;
    found.details.push(line);
    broken.set(what, line);
  };

  found.main.push(...(await mainCheck(now, alerted.main)));
  takeUntold(alerted, found);
  found.mergeGap = await mergeGapCheck?.(now, alerted.main.mergeGapTold);

  const readErrors = new Map<string, string>();
  const gatesError = openItemsError(p.openItemsPath);
  if (gatesError) readErrors.set("open-gates", `open-gates: ${gatesError}`);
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
  const holds = holdSnapshot(state, now, alerted.holdAnchor, ownerHolds);
  // Prune all obsolete keys on a successful snapshot. A failed read cannot renew a hold.
  alerted.holdAnchor = state !== undefined ? holds.anchors : { ...alerted.holdAnchor, ...holds.anchors };

  const freshErrors = raiseFaults(alerted.sourceErrors, readErrors);
  found.sourceErrors = freshErrors.length;
  found.ongoingSourceErrors = readErrors.size;
  found.details.push(...freshErrors.map((detail) => `source-error ${detail}`));
  // A source that cannot be read hides stuck work, so it is told, once like the row.
  found.stuck.push(...freshErrors.map((detail) => `the watchdog cannot read a source, so stuck work there is not seen: ${detail}`));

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
      const own = (row: Record<string, unknown>) => row.workflow === "watchdog-hourly" && (row.stage === "ask-owner" || row.action === "watchdog-delivery");
      const r = scanJsonl(
        LOG_PATH,
        cutoff,
        (row) => typeof row.outcome === "string" && isWorkflowFailureOutcome(row.outcome) && !own(row),
        (row) => {
          // Count a lost notice only when its workflow failure survives the same two-hour suppression.
          if (isLostNotice(row)) {
            found.notifyFailures++;
            const question = typeof row["ask"] === "string" ? `, question ${row["ask"]}` : "";
            found.stuck.push(`a notice was not delivered, so nobody knows what it said: ${row.workflow ?? "?"} run ${row.run ?? "?"}${question} (${row.outcome})`);
          }
          // The Coordinator's own clear keeps being skipped. This row exists only to say so.
          if (row.outcome === CLEAR_STALLED) found.stuck.push(`the Coordinator's scheduled clear is stuck: ${row.consecutiveSkips ?? "?"} skips in a row (last reason: ${row.reason ?? "?"})`);
          if (row.outcome === RECORD_UNREADABLE) found.stuck.push(`new T3 threads are refused tools on ${stewardHostname()}, because the check of what a thread may use cannot read T3's record. The reason is in ~/.local/state/agent-harness/guard.jsonl there, in the lines with record-unreadable`);
          return `${row.workflow ?? "?"} ${row.stage ? row.stage + " " : ""}${row.outcome}`;
        },
        { alerted, prefix: "failure", repeatKey: failureKey },
      );
      found.workflowFailures = r.count;
      found.details.push(...r.details);
    }
  } catch (err) {
    crash("cannot read workflows.jsonl", err);
  }

  // Reviews that are going in circles, from the review workflow's own rows in the action log. Earlier rounds are told only to the lead, by the review itself.
  try {
    const log = path.join(path.dirname(LOG_PATH), "../coordinator/actions.jsonl");
    for (const row of fs.existsSync(log) ? readJsonlRows(log, ACTION_LOG_TAIL_BYTES) : []) {
      const at = Date.parse(String(row.ts));
      if (row.action !== "review" || row.stage !== "circles" || row.outcome !== "churn" || !(Number(row.round) >= CIRCLES_FIRST_ROUND) || !(at >= cutoff)) continue;
      if (!firstSight(alerted, `circles|${row.run}`, at)) continue;
      found.churnAlerts += 1;
      noteStuck(found, `going in circles: ${row.repo}#${row.pr}, review round ${row.round}: ${row.reason}`);
    }
  } catch (err) {
    crash("cannot read actions.jsonl", err);
  }

  // 3. live T3 workflow runs: a failed run is stuck and counted here. A paused run is an open item (processOpenItems), not counted here. If the list itself cannot be had, that is a crash.
  let starts: Map<string, number> | undefined;
  try {
    const text = p.t3ListFile ? fs.readFileSync(p.t3ListFile, "utf8") : await runText(p.t3Bin, ["workflow", "list", "--json"], { timeout: 5_000 });
    starts = newestStarts(parseRuns(text));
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
    scanMissedWakes(now, alerted, found, starts);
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
  await collectQuiet(now, p.t3Db, p.sqliteBin, alerted, found, holds.threads).catch((err) => {
    found.quietInfo = `failed: ${String((err as Error).message ?? err).split("\n")[0].slice(0, 160)}`;
  });

  // Every check has run by now, so one that is not in `broken` works. A broken one stays a candidate on every scan and is told once.
  found.stuck.push(...raiseFaults(alerted.crashes, broken).map((line) => `a watchdog check does not work: ${line}`));

  pruneRows(alerted, cutoff);
  const problem = saveScan(p.alertedPath, alerted, alertedBefore, found);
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
// temp folder, so the real alerted file is untouched and nothing is told. Both paths must sit under the temp folder.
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
  await collectQuiet(now, proof.t3Db, p.sqliteBin, alerted, found).catch((err) => {
    found.quietInfo = `failed: ${String((err as Error).message ?? err).split("\n")[0].slice(0, 160)}`;
  });
  const problem = writeAlerted(proof.alertedPath, alerted);
  if (problem) found.details.push(`could not save the proof alerted file: ${problem}`);
  return found;
}

// How many faults a scan found. Diagnostics and faults told before never enter it.
function candidateCountOf(c: Candidates): number {
  return c.main.length + (c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0) + c.sourceErrors + c.workflowFailures + c.crashedRuns + c.traceErrors + c.planeSyncFailures + c.planeSyncStale
    + c.linksExpiring + c.missedWakes + c.churnAlerts + c.incompleteApprovals + c.stalledThreads + c.threadCheckFailures + c.orphanSubagents + c.stewardFaults + (c.carriedOver ?? 0);
}

export { candidateCountOf, scanCandidates, scanThreadsProof, judgeQuiet, quietSteps, quietStepOf, watchdogNow, watchdogPaths, deliverNotice, pendingAsks, tellCoordinator, trackGatesNow, scanOwnIncompleteApproval };
