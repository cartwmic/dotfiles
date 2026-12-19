import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { runCommand as runIntentCommand } from "../agent_check/intent-check.ts";
import { appendWorkflowRow, readThreadId, sendToThread } from "./ask-owner.ts";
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
  crashedRuns: number;
  // Not sent to triage and not part of the candidate count (they are already in workflowFailures): a notice that could not be delivered, or a run with no Coordinator thread to tell. The `[info]` guard never silences these.
  notifyFailures: number;
  traceErrors: number;
  // Plane work-item sync: a source (github, ticktick) whose newest attempt shows `consecutive_failures >= 2`, and a log that stopped being written.
  planeSyncFailures: number;
  planeSyncStale: number;
  // A T3 environment link (any link `t3 environment list` shows, whatever any config says) that is within 5 days of its expiry.
  linksExpiring: number;
  // A scheduled workflow approved on this host whose last row in workflows.jsonl is older than its period plus slack.
  missedWakes: number;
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
  // Churn (see churnTargets): `churnAlerts` is the vouch targets that started to churn on this scan (they count and go to triage); `churnTargets` is every target churning now, new or not (the scan row's measure).
  churnAlerts: number;
  churnTargets: number;
  // Written on every scan row, never sent to triage: one line each for the thread counts, the four stewards' readiness and the churn check.
  threadsInfo: string;
  stewardsInfo: string;
  churnInfo: string;
  // Quiet threads (see collectQuiet). Never part of the candidate count and never sent to triage: `quietInfo` is the scan row's line, `quietThreads` every selected thread, `quietToJudge` the ones judged this tick,
  // `quietItems` their ids (what the judge step reads), `quietLeft` the reported threads that left the selection this tick (written as rows after the alerted file is saved).
  quietInfo: string;
  quietThreads: number;
  quietToJudge: number;
  quietItems: QuietItem[];
  quietLeft: QuietLeft[];
  // Hard signals (Trust 2.2a): repeat plan failures and unreadable sources. Counted as candidates, never triaged down.
  planRepeatFlagged: number;
  // planRepeatNew: the flags whose count is new or changed this scan. Only those are hard signals for the card, so a standing flag raises no second card.
  planRepeatNew: number;
  sourceErrors: number;
  // Ledger workstreams: sources read, and items in them. Not a liveness flag.
  livenessSources: number;
  // I1 observability: each liveness source's status in this scan (ledger=ok|missing|error), or not-read when the switch is off.
  sourceStatus: string;
  livenessItems: number;
  // The waiver counters remain in the scan schema for runs journaled before the source retired.
  livenessFlagged: number;
  waiverRefused: number;
  waiverNew: number;
  // Every failed read-back at 30 minutes, a card's own included. Only the part that is not a card's can open a card (candidateCountOf).
  readbackFailures: number;
  // The card's own read-backs, counted within readbackFailures. Measured on the scan row, never a candidate: a card about a card would start a loop.
  cardReadbackFailures: number;
  // Failed sends and failed read-backs of a card's own notice (kind watchdog-alert). A diagnostic on the scan row, never a candidate.
  cardNoticeFailures: number;
  details: string[];
}

function emptyCandidates(): Candidates {
  return { mainAlerts: 0, sourceStatus: "ledger=not-read", livenessSources: 0, livenessItems: 0, livenessFlagged: 0, waiverRefused: 0, waiverNew: 0, readbackFailures: 0, cardReadbackFailures: 0, cardNoticeFailures: 0, planRepeatFlagged: 0, planRepeatNew: 0, sourceErrors: 0, agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, stalledThreads: 0, threadCheckFailures: 0, threadCheckStreak: 0, orphanSubagents: 0, stewardFaults: 0, churnAlerts: 0, churnTargets: 0, threadsInfo: "", stewardsInfo: "", churnInfo: "", quietInfo: "", quietThreads: 0, quietToJudge: 0, quietItems: [], quietLeft: [], details: [] };
}

const PLANE_SYNC_SOURCES = ["github", "ticktick"];
const PLANE_SYNC_FAILURE_STREAK = 2;
const PLANE_SYNC_STALE_MS = 6 * 3_600_000;
const PLANE_SYNC_TAIL_BYTES = 512 * 1024;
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
    t3Db: process.env.WATCHDOG_T3_DB || path.join(os.homedir(), ".t3/userdata/statev2.sqlite"),
    sqliteBin: process.env.WATCHDOG_SQLITE_BIN || "sqlite3",
    kubectlBin: process.env.WATCHDOG_KUBECTL_BIN || "kubectl",
    opBin: process.env.WATCHDOG_OP_BIN || "op",
    agentsRegister: process.env.WATCHDOG_AGENTS_REGISTER || path.join(os.homedir(), ".local/share/agent-harness/agents.json"),
    // Open items (S1): the shared file, and two test seams for T3's paused-run list and decision-card list (a file instead of `t3 workflow ... --json`).
    openItemsPath: path.join(path.dirname(LOG_PATH), "open-items.json"),
    t3PausedListFile: process.env.WATCHDOG_T3_PAUSED_LIST_FILE || "",
    t3QuestionsFile: process.env.WATCHDOG_T3_QUESTIONS_FILE || "",
  };
}

// The number that decides between "healthy" and an alert. It is the only place that decides it.
// Standing flags (planRepeatFlagged, waiverRefused) are on the scan row, not here: only new or changed ones count. A fresh waiver refusal is already in livenessFlagged, so it is counted once.
function candidateCountOf(c: Candidates): number {
  return c.mainAlerts + (c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0) + c.workflowFailures + c.crashedRuns + c.traceErrors + c.planeSyncFailures + c.planeSyncStale + c.linksExpiring + c.missedWakes + c.incompleteApprovals + c.stalledThreads + c.threadCheckFailures + c.orphanSubagents + c.stewardFaults + c.churnAlerts + c.planRepeatNew + c.sourceErrors + c.livenessFlagged + (c.readbackFailures - c.cardReadbackFailures);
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

// One alert per stuck run: a run already alerted at its current state is not counted again. Its id stays in `alerted.runs` while the failed run is listed, and is dropped when the run
// leaves the list (resumed, cancelled, finished) or its status, pause count or failure detail changes, so the next stuck state alerts again.
function newStuckRuns(rows: RunRow[], alerted: Alerted): string[] {
  const live = new Set(rows.map((r) => r.id));
  for (const id of Object.keys(alerted.runs)) if (!live.has(id)) delete alerted.runs[id];
  const fresh: string[] = [];
  for (const r of rows) {
    const state = `${r.status}|${r.pauses}|${r.detail}`;
    if (alerted.runs[r.id] === state) continue;
    alerted.runs[r.id] = state;
    fresh.push(describeRun(r));
  }
  return fresh;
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
// refreshes it, so a failure retried every 30 minutes never alerts again, while one that stopped and came back 2 hours later does. (Clearing it by scan would alert on every vouch run: the window is 12 minutes.)
const FAILURE_REARM_MS = 2 * 3_600_000;
function pruneFailures(alerted: Alerted, now: number): void {
  for (const [key, at] of Object.entries(alerted.failures)) if (!(Number(at) >= now - FAILURE_REARM_MS)) delete alerted.failures[key];
}

// What makes two failure rows the same failure: workflow, stage, outcome and detail, with no time and no run. A row with no detail therefore matches every run of that workflow with the same stage and outcome.
const failureKey = (row: Record<string, unknown>): string => `${row.workflow ?? ""}|${row.stage ?? ""}|${row.outcome ?? ""}|${row.detail ?? ""}`;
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
      if (once && !firstSight(once.alerted, `${once.prefix}|${row.utc}|${row.workflow ?? ""}|${row.stage ?? ""}|${row.outcome ?? ""}|${row.detail ?? ""}`, rowTime(row))) continue;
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

// What the watchdog already alerted on, so one fault raises one alert and not one a scan. Keys: `plane` (source -> the `ts` of the row that showed the streak), `planeStale` (the newest `ts` of a stale log),
// `wake` (workflow -> its last row's utc, or "never"), `link` (environment id -> the expiresAt alerted), `seen` (workflow -> when the watchdog first saw it approved with no row, the start of its grace),
// `approval` (schedule -> "incomplete" once alerted: it is enabled here but has no approved_by or approved_at), `runs` (T3 run id -> the `status|pauses|detail` it was alerted at: a failed run that stays failed is one
// alert, not one per scan), `rows` (a counted log row's key -> its time in ms: a row inside the overlap of two scans is counted once), `agentCheck` ("active" while an agent-check error episode, 5 or more in an hour, is alerted),
// `threads` (`<thread id>|<run id>` of a stalled thread, or "unavailable" while T3's state cannot be read -> the detail alerted), `orphans` (subagent id -> detail), `stewards` (`<steward>|<fault>`, or "cluster" while the cluster
// cannot be read -> the detail alerted), `failures` (a repeated workflow failure's key -> when it was last seen, in ms), `churn` (`vouch|<run>|<file>` of a churning target -> the detail alerted).
// A fault that clears removes its key, so the next one alerts again. The scan row is still logged on every scan.
interface Alerted {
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
  churn: Record<string, string>;
  failures: Record<string, string>;
  // Quiet threads: `quiet` (thread id -> the key `<message id>|<step>` it was judged at, that message id and the verdict word) and `quietTries` (thread id -> its failed judge calls, see recordQuietFailure).
  quiet: Record<string, QuietEntry>;
  quietTries: Record<string, QuietTries>;
  // L1 liveness: ledger item id -> the evidence (missing-handoff and its tasks) last alerted. An unchanged flag raises no second notice.
  liveness: Record<string, string>;
  // Hold id -> first seen in ms, optionally prefixed by owner:<park event ms>| for ledger holds.
  holdAnchor: Record<string, string>;
  // L2-L3: ledger item id -> when its flag was first seen (ISO), and -> when its one Main escalation was attempted (ISO).
  liveSince: Record<string, string>;
  mainEscalated: Record<string, string>;
  // R-repeat (Trust 2.2a): item -> the plan-failure count last alerted for it. An unchanged count raises no second alert; a flag that clears drops its entry. Optional, so an older state file still loads.
  repeat?: Record<string, string>;
  // R6-R9 (Trust 2.2a): repeat item -> when its flag was first seen (ISO), and -> its one Main escalation (ISO). Optional, so an older state file still loads.
  repeatSince?: Record<string, string>;
  repeatMain?: Record<string, string>;
  // The real T3 run ids of each standing repeat item, kept so an open gate on one of them still holds the item after its rows leave the six-hour window. Rebuilt each scan from the standing items, so a cleared item's ids go with it.
  repeatRuns?: Record<string, string[]>;
  // B1 receipts (Trust 2.2a): one record per watchdog send, written by deliverNotice and read back by readbackPass. Optional, so a state file from before this change still loads.
  deliveries?: DeliveryRecord[];
  // Repeat false alerts (Trust 2.2a): `<item>|<reason>|<episode>` -> the scan time it was written. The episode is the ISO time the item was first flagged, so each episode is written once. Removed when the item clears. Optional, so an older state file still loads.
  falseAlerts?: Record<string, string>;
  // Liveness false alerts (Trust 2.2a): item -> the alert episode (ISO) its false-alert row was written for. Removed when the item clears.
  liveFalse: Record<string, string>;
  // Daily cohort (Trust 2.2a). `cohort`: `<UTC day>|<item>` -> the item's first flag that day (ISO), then `|` and the time a run of the item prepared within 24 hours of that flag, once. Kept until the day is reported.
  // `prepBuffer`: run -> its earliest preparation time, kept while the run's item is not yet known (pruned 30 hours after the preparation).
  // `dayCounts`: `<day>|repeat-false` and `<day>|liveness-false`. `incomplete`: day -> why that day is not complete. `reportedDay`: the last day reported. `repeatScanAt`: the last successful plan-repeat read (ISO).
  cohort: Record<string, string>;
  prepBuffer: Record<string, string>;
  dayCounts: Record<string, number>;
  incomplete: Record<string, string>;
  reportedDay: string;
  repeatScanAt: string;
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
  outcome: "pending" | "sent" | "not-sent" | "confirmed" | "readback-failed";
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
  // The items the notice names (a liveness or repeat flag, or a main escalation): how a driver matches the notice to its items.
  items?: string[];
  // Set only on a Watchdog send that exited 130: the exit code, and the one read-back at the saved destination ("off" when read-back is disabled). Absent on every other send.
  exitCode?: number;
  readback?: "confirmed" | "pending" | "incomplete" | "off";
}

// Daily cohort state (Trust 2.2a) is checked on load. A map entry of the wrong shape is dropped, so a damaged file costs a count, never a crash.
const DAY_KEY = /^\d{4}-\d{2}-\d{2}$/;
const isIso = (v: unknown): v is string => typeof v === "string" && Number.isFinite(Date.parse(v));
function isoMap(v: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (k !== "" && isIso(x)) out[k] = x;
  return out;
}
// `<day>|<item>` -> `<iso>` or `<iso>|<iso>`.
function cohortMap(v: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) {
    for (const [k, x] of Object.entries(v)) {
      if (!DAY_KEY.test(k.slice(0, 10)) || k.slice(10, 11) !== "|" || k.length <= 11 || typeof x !== "string") continue;
      const [first, second] = x.split("|");
      if (isIso(first) && (second === undefined || isIso(second))) out[k] = x;
    }
  }
  return out;
}
function countMap(v: unknown): Record<string, number> {
  const out: Record<string, number> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (k !== "" && Number.isInteger(x) && (x as number) >= 0) out[k] = x as number;
  return out;
}

// `repeatRuns`: item -> the T3 run ids its unresolved episode has had (its gate associations). Only non-empty strings survive a load.
// Not truncated: a cap kept the oldest ids and dropped the newest, so an open gate on a newer run stopped holding its item.
function runIdMap(v: unknown): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) {
    for (const [k, x] of Object.entries(v)) {
      if (k !== "" && Array.isArray(x)) out[k] = [...new Set(x.filter((s): s is string => typeof s === "string" && s !== ""))];
    }
  }
  return out;
}

function readAlerted(file: string): Alerted {
  const empty: Alerted = { main: {}, liveness: {}, holdAnchor: {}, liveSince: {}, mainEscalated: {}, plane: {}, planeStale: "", wake: {}, link: {}, seen: {}, approval: {}, runs: {}, rows: {}, agentCheck: "", threads: {}, threadFailStreak: 0, orphans: {}, stewards: {}, churn: {}, failures: {}, quiet: {}, quietTries: {}, repeat: {}, repeatSince: {}, repeatMain: {}, repeatRuns: {}, deliveries: [], falseAlerts: {}, liveFalse: {}, cohort: {}, prepBuffer: {}, dayCounts: {}, incomplete: {}, reportedDay: "", repeatScanAt: "" };
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return empty;
    const map = (v: unknown): Record<string, string> => {
      const out: Record<string, string> = {};
      if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
      return out;
    };
    // Start from the raw file so a key this reader does not name yet (repeatSince, repeatMain, falseAlerts) survives every load and save.
    return { ...raw, main: map(raw.main), liveness: map(raw.liveness), holdAnchor: map(raw.holdAnchor), liveSince: map(raw.liveSince), mainEscalated: map(raw.mainEscalated), deliveries: Array.isArray(raw.deliveries) ? raw.deliveries : [], repeat: map(raw.repeat), repeatSince: map(raw.repeatSince), repeatMain: map(raw.repeatMain), repeatRuns: runIdMap(raw.repeatRuns), falseAlerts: map(raw.falseAlerts), liveFalse: isoMap(raw.liveFalse), cohort: cohortMap(raw.cohort), prepBuffer: isoMap(raw.prepBuffer), dayCounts: countMap(raw.dayCounts), incomplete: map(raw.incomplete), reportedDay: typeof raw.reportedDay === "string" && DAY_KEY.test(raw.reportedDay) ? raw.reportedDay : "", repeatScanAt: isIso(raw.repeatScanAt) ? raw.repeatScanAt : "", plane: map(raw.plane), planeStale: typeof raw.planeStale === "string" ? raw.planeStale : "", wake: map(raw.wake), link: map(raw.link), seen: map(raw.seen), approval: map(raw.approval), runs: map(raw.runs), rows: map(raw.rows), agentCheck: typeof raw.agentCheck === "string" ? raw.agentCheck : "", threads: map(raw.threads), threadFailStreak: Number.isInteger(raw.threadFailStreak) && raw.threadFailStreak >= 0 ? raw.threadFailStreak : 0, orphans: map(raw.orphans), stewards: map(raw.stewards), churn: map(raw.churn), failures: map(raw.failures), quiet: quietMap(raw.quiet), quietTries: triesMap(raw.quietTries) };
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
    found.details.push(`plane-sync ${source} failed ${streak} times in a row (outcome ${String(entry?.outcome ?? "?")}, error ${String(entry?.error_class ?? "?")}, last ${ts || "?"})`);
  }
  let newest = "";
  for (let i = rows.length - 1; i >= 0 && !newest; i--) if (typeof rows[i].ts === "string" && !Number.isNaN(Date.parse(rows[i].ts as string))) newest = rows[i].ts as string;
  if (newest && now - Date.parse(newest) > PLANE_SYNC_STALE_MS) {
    if (alerted.planeStale !== newest) {
      alerted.planeStale = newest;
      found.planeSyncStale += 1;
      found.details.push(`plane-sync log is stale: newest row ${newest} (more than 6 hours ago; is plane-sync.timer running?)`);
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
    found.details.push(`T3 link "${String(row.label ?? row.environmentId)}" (${row.environmentId}) expires ${row.expiresAt} (${days} days left)`);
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
        if (row && typeof row.workflow === "string" && !Number.isNaN(at) && at > (last[row.workflow] ?? 0)) last[row.workflow] = at;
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
    found.details.push(`missed wake: ${name} has not logged since ${lastAt === undefined ? "the watchdog first saw it (no row yet)" : key} (expected every ${period.everyMs ? Math.round(period.everyMs / 60_000) + " minutes" : "day"})`);
  }
}

function scanIncompleteApprovals(raw: string, host: string, entries: string[], alerted: Alerted, found: Candidates): void {
  const incomplete = entries.filter((n) => scheduleApproval(raw, n, host).reason === "approval-incomplete");
  for (const name of Object.keys(alerted.approval)) if (!incomplete.includes(name)) delete alerted.approval[name];
  for (const name of incomplete) {
    if (alerted.approval[name] !== undefined) continue;
    alerted.approval[name] = "incomplete";
    found.incompleteApprovals += 1;
    found.details.push(`approval incomplete: ${name} is enabled on ${host} but has no approved_by or approved_at (YYYY-MM-DD) in schedule-approvals.yaml, so it will not run`);
  }
}

// The watchdog's own entry is the one nobody else watches: when it is enabled on this host but incomplete, the watchdog does not run its scans, but it still says so, once (the same alert, the same dedupe).
// It reads and alerts only: nothing else it would do runs.
function scanOwnIncompleteApproval(): Candidates {
  const found = emptyCandidates();
  try {
    const raw = fs.readFileSync(approvalsPath(), "utf8");
    const p = commonPaths();
    const alerted = readAlerted(p.alertedPath);
    const before = JSON.stringify(alerted);
    const entries = [...raw.matchAll(/^  ([A-Za-z0-9_-]+):\s*$/gm)].map((m) => m[1]);
    scanIncompleteApprovals(raw, stewardHostname(), entries, alerted, found);
    if (JSON.stringify(alerted) !== before) {
      const problem = writeAlerted(p.alertedPath, alerted);
      if (problem) found.details.push(`could not save ${path.basename(p.alertedPath)} (alerts may repeat): ${problem}`);
    }
  } catch {
    // no readable approvals file: nothing to alert about
  }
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
function raiseFaults(map: Record<string, string>, current: Map<string, string>): string[] {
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
      found.details.push(detail);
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
    found.details.push(...stalledFresh, ...orphanFresh);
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
      found.details.push(detail);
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
      found.details.push(...fresh);
      return cluster(`kubectl failed for ${unreadNames.join(", ")}`, lines);
    }
    const fresh = raiseFaults(alerted.stewards, current); // `cluster` is not in `current`, so a good read clears it
    found.stewardFaults += fresh.length;
    found.details.push(...fresh);
    return lines.join("; ");
  } catch (err) {
    return cluster(String((err as Error).message ?? err).split("\n")[0].slice(0, 120), unknownLines);
  } finally {
    if (dir) fs.rmSync(dir, { recursive: true, force: true });
  }
}

// ---- Churn: the same vouch target keeps ending without converging (model-free, from workflows.jsonl only) ----
// A target is a vouch `run` (a re-run with a -N key suffix writes the same `run`) and its `file`. Looking only at the rows of the last CHURN_WINDOW_HOURS and only since the target's latest passed `end`, it is churning when it has
// CHURN_NOT_PASSED or more `round` rows that did not pass, or CHURN_MAXROUNDS_RELAUNCH or more `max-rounds` ends that were followed by a later `start` (a relaunch). A max-rounds end with no later start is a run that ended and has
// not been retried: not churn. Each limit can be changed with an env var (or watchdog.env) read at every scan; `STEWARD_WATCHDOG_CHURN=0` turns the check off.
const CHURN_WINDOW_HOURS = 6;
const CHURN_NOT_PASSED = 6;
const CHURN_MAXROUNDS_RELAUNCH = 1;
interface ChurnLimits { windowHours: number; notPassed: number; relaunches: number }
const churnLimits = (): ChurnLimits => ({
  windowHours: watchdogInt("WATCHDOG_CHURN_WINDOW_HOURS", CHURN_WINDOW_HOURS, 1, 720),
  notPassed: watchdogInt("WATCHDOG_CHURN_NOT_PASSED", CHURN_NOT_PASSED, 1, 100_000),
  relaunches: watchdogInt("WATCHDOG_CHURN_MAX_ROUNDS", CHURN_MAXROUNDS_RELAUNCH, 1, 100_000),
});
interface Churn { detail: string; runName: string; file: string; maxRounds: number; followed: number; notPassed: number; firstAt: number }

// Pure: the churning targets in `rows` (file order), keyed `vouch|<run>|<file>`. A row with no usable time, or that is not a vouch row of a named run, is skipped.
function churnTargets(rows: Record<string, unknown>[], now: number, limits: ChurnLimits): Map<string, Churn> {
  const cutoff = now - limits.windowHours * 3_600_000;
  const files = new Map<string, string>(); // each run's latest file, from every row: only start and end rows carry it, and the key must stay stable when they age out
  const state = new Map<string, { notPassed: number; maxRounds: number; pending: number; followed: number; firstAt: number }>();
  for (const row of rows) {
    if (row.workflow !== "vouch" || typeof row.run !== "string" || row.run === "") continue;
    if (typeof row.file === "string" && row.file !== "") files.set(row.run, row.file);
    const at = rowTime(row);
    if (!(at >= cutoff)) continue;
    const st = state.get(row.run) ?? { notPassed: 0, maxRounds: 0, pending: 0, followed: 0, firstAt: Number.NaN };
    state.set(row.run, st);
    const first = () => { if (!(st.firstAt <= at)) st.firstAt = at; };
    if (row.stage === "end" && row.passed === true) {
      Object.assign(st, { notPassed: 0, maxRounds: 0, pending: 0, followed: 0, firstAt: Number.NaN }); // converged: only later rows count
    } else if (row.stage === "round" && row.outcome === "not-passed") {
      st.notPassed += 1;
      first();
    } else if (row.stage === "end" && row.outcome === "max-rounds") {
      st.maxRounds += 1;
      st.pending += 1;
      first();
    } else if (row.stage === "start") {
      st.followed += st.pending; // a refused start is still a relaunch attempt
      st.pending = 0;
    }
  }
  const out = new Map<string, Churn>();
  for (const [run, st] of state) {
    if (st.notPassed < limits.notPassed && st.followed < limits.relaunches) continue;
    const file = files.get(run) ?? "?";
    const hours = (Math.max(0, now - st.firstAt) / 3_600_000).toFixed(1);
    out.set(`vouch|${run}|${file}`, { detail: `churn: vouch ${run} (${file}): ${st.maxRounds} max-rounds ends (${st.followed} followed by a relaunch), ${st.notPassed} not-passed rounds, churning for ${hours} h`, runName: run, file, maxRounds: st.maxRounds, followed: st.followed, notPassed: st.notPassed, firstAt: st.firstAt });
  }
  return out;
}

// Reads the log once (never a model, sqlite, kubectl or the network) and raises each new churning target once. A missing log is no fault and clears what was remembered. An unreadable log throws before anything is
// raised or cleared, so a failed read never forgets a key.
function scanChurn(alerted: Alerted, found: Candidates, now: number): void {
  const current = fs.existsSync(LOG_PATH) ? churnTargets(readJsonlRows(LOG_PATH, PENDING_TAIL_BYTES), now, churnLimits()) : new Map<string, Churn>();
  const fresh = raiseFaults(alerted.churn, new Map([...current].map(([k, v]) => [k, v.detail])));
  found.churnTargets = current.size;
  found.churnAlerts = fresh.length;
  found.details.push(...fresh);
  found.churnInfo = current.size === 0 ? "ok" : `${current.size} churning (${fresh.length} new): ${[...current.values()].map((c) => `${c.runName}|${c.file}`).join(", ")}`;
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
const sqlQuote = (v: string): string => `'${v.replace(/'/g, "''")}'`;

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
  if (row.owner_held === true) return true;
  const actor = typeof row.parked_by === "string" ? row.parked_by.trim() : "";
  if (actor) return /^(owner|michael)$/i.test(actor);
  const event = Date.parse(String(row.parked_at));
  if (!Number.isFinite(event)) return false;
  if (Date.parse(String(row.updated_at)) === event) return /^(owner|michael)$/i.test(String(row.updated_by).trim());
  // A pane move replaces updated_by. Remember the observed actor only for this exact park event.
  return prior?.startsWith(`owner:${event}|`) === true;
}

function ledgerItems(rows: unknown[], prior: Record<string, string>): LedgerItem[] {
  const str = (v: unknown): string => (typeof v === "string" ? v.trim() : "");
  const items: LedgerItem[] = [];
  rows.forEach((row, index) => {
    if (typeof row !== "object" || row === null) return;
    const w = row as Record<string, unknown>;
    if (str(w.closed_at) || str(w.status).toLowerCase() === "done") return;
    const owner = [w.pane, w.conversation].map(stripT3Prefix).filter(Boolean);
    const id = `ledger:${str(w.name) || `row-${index + 1}`}`;
    const parkedAt = Date.parse(str(w.parked_at));
    const unparkedAt = Date.parse(str(w.unparked_at));
    const park = str(w.status).toLowerCase() === "parked" && Number.isFinite(parkedAt)
      && (!str(w.unparked_at) || parkedAt > unparkedAt) && str(w.parked_why) && owner.length;
    items.push({
      id, owner, unparkedAt,
      parkedAt: park ? parkedAt : NaN, byOwner: Boolean(park) && ownerAuthored(w, prior[id]),
    });
  });
  return items;
}

// The Coordinator's hand-over uses one Markdown list item with literal thread ids or ledger names in backticks.
// Accept the existing "Intentionally parked (do not wake ...):" heading. Ordinary prose never parks work.
// Explicit "- **Owner-held:** `thread-id`" entries last until removed. Coordinator parks retain their original 24 h clock.
export function holdSnapshot(rows: unknown[], state: string, now: number, prior: Record<string, string>) {
  const items = ledgerItems(rows, prior);
  const threads = new Set<string>();
  const heldItems = new Set<string>();
  const anchors: Record<string, string> = {};
  const parked = new Map<string, boolean>();
  for (const line of state.split(/\r?\n/)) {
    const match = /^\s*[-*] \*\*(Intentionally parked|Parked|Owner-held)(?: \([^)]*\))?:\*\*\s*(.*)$/i.exec(line);
    if (!match) continue;
    for (const [, ref] of match[2].matchAll(/`([^`]+)`/g)) {
      const id = stripT3Prefix(ref);
      if (THREAD_ID_RE.test(id)) parked.set(id, parked.get(id) || match[1].toLowerCase() === "owner-held");
    }
  }
  const active = (key: string, at: number, byOwner: boolean, item?: LedgerItem) => {
    // Older records stored an evidence hash before the timestamp.
    const saved = Number(prior[key]?.split("|").pop());
    // A release between scans ends the old clock. Editing a park without releasing it cannot renew it.
    const released = item && item.unparkedAt >= saved && item.unparkedAt < at;
    const anchor = Math.min(Number.isFinite(saved) && !released ? saved : now, at, now);
    anchors[key] = item?.byOwner ? `owner:${at}|${anchor}` : String(anchor);
    return byOwner || now < anchor + HOLD_CAP_MS;
  };
  for (const item of items) {
    const matches = [item.id, item.id.slice(7), ...item.owner].filter(id => parked.has(id));
    if (matches.length && !Number.isFinite(item.parkedAt)) item.parkedAt = now;
    if (!Number.isFinite(item.parkedAt)) continue;
    const held = active(item.id, item.parkedAt, item.byOwner || matches.some(id => parked.get(id)), item);
    if (held) {
      heldItems.add(item.id);
      for (const thread of item.owner) threads.add(thread);
    }
    for (const id of matches) parked.delete(id);
  }
  for (const [id, byOwner] of parked) if (active(`state:${id}`, now, byOwner)) threads.add(id);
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


// Reads `thread show` for one task: live when it has an active run, background tasks, a blocked thread wait or a pending request. A thread that is gone (the CLI says "is no longer available", as the scratch probe showed) is "missing", which counts toward the flag.
async function threadLiveState(t3Bin: string, id: string): Promise<"live" | "idle" | "missing"> {
  const run = await runCommandResult(t3Bin, ["thread", "show", "--messages", "1", "--json", id], { timeout: LEDGER_TIMEOUT_MS });
  if (run.timedOut) throw new Error("thread show timed out");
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
// The flags a late row can prove wrong (Trust 2.2a): an activity-based stall, not a waiver or a closed dependency.
const STALL_FLAG_KINDS = new Set(["missing-handoff", "hold-expired"]);
const evidenceHash = (evidence: string): string => createHash("sha256").update(evidence).digest("hex").slice(0, 16);
// `dest` is the configured Coordinator thread (readThreadId), the destination a flag's notice is keyed to.
async function ledgerLiveness(items: LedgerItem[], held: Set<string>, p: ReturnType<typeof watchdogPaths>, now: number, alerted: Alerted, askRefs: Set<string> = new Set(), dest = ""): Promise<{ open: string[]; fresh: string[]; cleared: string[]; errors: string[]; early: string[] }> {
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
  const errors: string[] = [];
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
        live = (await threadLiveState(p.t3Bin, task)) === "live";
      } catch (err) {
        readFailed = true;
        errors.push(`thread-read ${item.id}: ${String((err as Error).message ?? err).split("\n")[0]}`);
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
  return { open, fresh, cleared, errors, early: [...early] };
}

// Scans the sources. Nothing throws: a source that cannot be read is itself a crash of the watchdog's own check, so it counts as one (fail closed).
// Repeat plan failures (Trust 2.2a, R1-R2 part). Reads the workflow log backwards from its end in 1 MiB chunks, stopping at the first row older than the six-hour window.
// Only `change` rows count, and only terminal `end` rows decide failure or completion. Runs are grouped by work item (the `item` on the `plane-run-end` row); a run with no item is its own group, never dropped.
// An item is flagged at two or more plan failures since its progress. Progress: prepare-worktree created or branch-exists, or a completed end, in any run of the item.
// A window the 64 MiB read cap does not reach is a named source error, never a quiet scan. An unreadable log is a named source error too.
// Open-gate suppression and the R6-R9 escalation are built (scanCandidates). Not built: recorded-park suppression. No park record is written (gate-park refuses --until, --on and --why), so no item is held by a park.
const PLAN_REPEAT_WINDOW_MS = 6 * 3_600_000;
const PLAN_REPEAT_MIN_FAILURES = 2;
const PLAN_REPEAT_LOG_CAP = 64 * 1024 * 1024;
const PLAN_REPEAT_CHUNK = 1024 * 1024;
// The rows of the window, newest first, and whether the window was reached (a row older than it, or the file start). The cap stops the read, so an unreached window is never read as quiet.
function readPlanRepeatWindow(file: string, since: number): { rows: Record<string, unknown>[]; reached: boolean } {
  const rows: Record<string, unknown>[] = [];
  const fd = fs.openSync(file, "r");
  try {
    let pos = fs.fstatSync(fd).size;
    let read = 0;
    let head: Buffer = Buffer.alloc(0); // the start of a line whose first bytes are in an earlier chunk
    // false once the line is older than the window
    const takeLine = (line: Buffer): boolean => {
      const text = line.toString("utf8").trim();
      if (!text) return true;
      let row: Record<string, unknown>;
      try {
        row = JSON.parse(text);
      } catch {
        return true;
      }
      const utc = typeof row.utc === "string" ? Date.parse(row.utc) : NaN;
      if (Number.isFinite(utc) && utc < since) return false;
      rows.push(row);
      return true;
    };
    while (pos > 0) {
      if (read >= PLAN_REPEAT_LOG_CAP) return { rows, reached: false };
      const size = Math.min(PLAN_REPEAT_CHUNK, pos);
      pos -= size;
      const chunk = Buffer.alloc(size);
      fs.readSync(fd, chunk, 0, size, pos);
      read += size;
      const joined = Buffer.concat([chunk, head]);
      let end = joined.length;
      let nl = end > 0 ? joined.lastIndexOf(0x0a, end - 1) : -1;
      while (nl >= 0) {
        if (!takeLine(joined.subarray(nl + 1, end))) return { rows, reached: true };
        end = nl;
        nl = end > 0 ? joined.lastIndexOf(0x0a, end - 1) : -1;
      }
      head = joined.subarray(0, end); // the piece before the first newline may start mid-line, so it waits for the next chunk
    }
    takeLine(head); // the first line of the file
    return { rows, reached: true };
  } finally {
    fs.closeSync(fd);
  }
}
// The open gates in open-items.json. `runs`: each gate's runId -> when it was first seen (ms; Infinity if unknown). Only a `kind: "gate"` record holds a run (Trust 2.2a): a card or a paused run never does. `owners`: each open record's ownerThread, for every kind but a paused run (L6: an item waiting on its owner is not stalled).
// A file that is missing means no gate is open. A file that is there but cannot be read is an `error`, never "no gate open".
function readOpenGates(file: string): { runs: Map<string, number>; owners: Set<string>; error: string } {
  const runs = new Map<string, number>();
  const owners = new Set<string>();
  const isMap = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === "object" && !Array.isArray(value);
  let data: unknown;
  try {
    data = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    // A parse error can include part of the input. Keep it out of notices.
    const missing = (err as { code?: unknown })?.code === "ENOENT";
    return { runs, owners, error: missing ? "" : err instanceof SyntaxError ? "invalid JSON" : "cannot read open items" };
  }
  if (!isMap(data) || !isMap(data.items)) return { runs, owners, error: "expected an items map" };
  for (const v of Object.values(data.items)) {
    if (!isMap(v) || typeof v.kind !== "string" || !v.kind.trim() ||
        (v.ownerThread != null && typeof v.ownerThread !== "string") ||
        (v.kind === "gate" && v.runId != null && typeof v.runId !== "string")) {
      // Do not use a partial list of holds when a later entry is corrupt.
      return { runs: new Map(), owners: new Set(), error: "invalid open item" };
    }
    if (v.kind === "paused-run") continue;
    const owner = stripT3Prefix(v.ownerThread);
    if (owner !== "") owners.add(owner);
    if (v.kind !== "gate") continue;
    if (typeof v.runId === "string" && v.runId !== "") {
      const first = typeof v.firstSeen === "string" ? Date.parse(v.firstSeen) : NaN;
      const at = Number.isFinite(first) ? first : Infinity;
      runs.set(v.runId, Math.min(runs.get(v.runId) ?? Infinity, at));
    }
  }
  return { runs, owners, error: "" };
}

// The earliest time an open gate was first seen on one of these T3 run ids (ms), or undefined when none of them has an open gate.
function heldAtGate(t3Runs: string[], gateRuns: Map<string, number>): number | undefined {
  const times = t3Runs.map((r) => gateRuns.get(r)).filter((t): t is number => t !== undefined);
  return times.length > 0 ? Math.min(...times) : undefined;
}

// Repeat false alerts (Trust 2.2a): one `false-alert` row per item, reason and alert episode. `episode` is the ISO time the item was first flagged, so a later episode of the same item writes its own row.
// The day's count goes to the scan day, when the row is written, so a day already reported never changes.
function recordFalseAlert(alerted: Alerted, item: string, reason: string, episode: string, scanUtc: string): void {
  const key = `${item}|${reason}|${episode}`;
  alerted.falseAlerts = alerted.falseAlerts ?? {};
  if (alerted.falseAlerts[key] !== undefined) return;
  alerted.falseAlerts[key] = scanUtc;
  const countKey = `${scanUtc.slice(0, 10)}|repeat-false`;
  alerted.dayCounts[countKey] = (alerted.dayCounts[countKey] ?? 0) + 1;
  appendWorkflowLog("watchdog-hourly", "false-alert", `${item} ${reason}`, { action: "plan-repeat", item, reason, scanUtc });
}

// Daily cohort (Trust 2.2a). A run's build preparation counts for an item's cohort entry when it falls after that entry's first flag and within 24 hours of it; each entry takes one.
const PREP_FOLLOW_MS = DAY_MS;
const PREP_BUFFER_MS = 30 * 3_600_000;
function attachPrep(alerted: Alerted, item: string, prepMs: number): void {
  for (const k of Object.keys(alerted.cohort)) {
    if (k.slice(k.indexOf("|") + 1) !== item) continue;
    const value = alerted.cohort[k];
    if (value.includes("|")) continue;
    const alertMs = Date.parse(value);
    if (prepMs > alertMs && prepMs <= alertMs + PREP_FOLLOW_MS) alerted.cohort[k] = `${value}|${new Date(prepMs).toISOString()}`;
  }
}

// Daily report (Trust 2.2a). Days are UTC: `day` is YYYY-MM-DD.
const dayOf =(ms: number): string => new Date(ms).toISOString().slice(0, 10);
const dayStart = (day: string): number => Date.parse(`${day}T00:00:00Z`);
function markIncomplete(alerted: Alerted, day: string, why: string): void {
  if (day <= alerted.reportedDay || alerted.incomplete[day] !== undefined) return;
  alerted.incomplete[day] = why;
}
// Called on every successful read, before anything is recorded. The first read counts the day before it as reported, so the day of the first read is reported as incomplete.
// A read after a gap of more than six hours leaves unread every day whose two-day window (its day and the next) overlaps the gap.
function markUnreadDays(alerted: Alerted, now: number): void {
  if (alerted.reportedDay === "") alerted.reportedDay = dayOf(now - DAY_MS);
  const prev = Date.parse(alerted.repeatScanAt);
  if (!Number.isFinite(prev)) {
    for (let d = dayStart(alerted.reportedDay) + DAY_MS; d <= now; d += DAY_MS) markIncomplete(alerted, dayOf(d), "the first plan-repeat read: nothing before it was read");
    return;
  }
  if (now - prev <= PLAN_REPEAT_WINDOW_MS) return;
  for (let d = Math.floor(prev / DAY_MS) * DAY_MS - 2 * DAY_MS; d < now; d += DAY_MS) {
    if (d + 2 * DAY_MS > prev) markIncomplete(alerted, dayOf(d), "no plan-repeat read for more than six hours in this day's window");
  }
}
// The daily rows that are due, oldest day first: a day is due at its second midnight (UTC), so every alert on it has its full 24 hours. Its cohort, counts and gap note are pruned here, and reportedDay moves on.
// The days due after a switch-off are the days of that switch-off, so the backlog is bounded by it. The caller writes the rows only after the state is saved; a failed save drops them, and the next scan builds them again.
function takeDailyReports(alerted: Alerted, now: number, scanIso: string): { day: string; fields: Record<string, unknown> }[] {
  const out: { day: string; fields: Record<string, unknown> }[] = [];
  for (let d = dayStart(alerted.reportedDay) + DAY_MS; d + 2 * DAY_MS <= now; d += DAY_MS) {
    const day = dayOf(d);
    const keys = Object.keys(alerted.cohort).filter((k) => k.startsWith(`${day}|`));
    const flags = keys.length;
    const prepReached = keys.filter((k) => alerted.cohort[k].includes("|")).length;
    const why = alerted.incomplete[day] ?? "";
    out.push({
      day,
      fields: {
        day,
        scanUtc: scanIso,
        flags,
        prepReached,
        reachedPrep24hShare: flags === 0 ? null : Number((prepReached / flags).toFixed(2)),
        falseAlerts: alerted.dayCounts[`${day}|repeat-false`] ?? 0,
        livenessFalseAlerts: alerted.dayCounts[`${day}|liveness-false`] ?? 0,
        complete: why === "",
        incompleteReason: why,
      },
    });
    for (const k of keys) delete alerted.cohort[k];
    for (const k of Object.keys(alerted.dayCounts)) if (k.startsWith(`${day}|`)) delete alerted.dayCounts[k];
    delete alerted.incomplete[day];
    alerted.reportedDay = day;
  }
  return out;
}

// One flagged repeat item, with the six fields its notice names (R6): item, count, reasons, latest run, owner, next action.
type RepeatItem = { key: string; evidence: string; count: number; reasons: string[]; latestRun: string; owner: string };
// `gateRuns` are the runs with an open gate (open-items.json). An item of a gated run is held, not flagged: it stays in the saved state, so it is not cleared and raised again later.
// `clearedAt` is each item whose latest run made qualifying progress in the window: the time of that progress. The caller clears a flag only when it is after the flag was first seen.
function planRepeatScan(now: number, gateRuns: Map<string, number> = new Map()): { flagged: number; sourceError: string; details: string[]; items?: RepeatItem[]; held?: string[]; runItems?: Map<string, string>; prepRuns?: { run: string; item: string; at: number }[]; clearedAt?: Map<string, number>; t3Runs?: Record<string, string[]> } {
  if (!fs.existsSync(LOG_PATH)) return { flagged: 0, sourceError: "", details: [] };
  const since = now - PLAN_REPEAT_WINDOW_MS;
  let window: { rows: Record<string, unknown>[]; reached: boolean };
  try {
    window = readPlanRepeatWindow(LOG_PATH, since);
  } catch (err) {
    return { flagged: 0, sourceError: "plan-repeat-log", details: [`source-error plan-repeat-log: ${String((err as Error).message ?? err).split("\n")[0]}`] };
  }
  if (!window.reached) return { flagged: 0, sourceError: "log-window", details: ["source-error log-window: the six-hour window is not reached within 64 MiB of the log, so the repeat check cannot read it"] };
  const runItem = new Map<string, string>();
  const runLast = new Map<string, number>();
  // A run's start is its first row in the window. Runs are ordered by that start, never by when a row was written.
  const runStart = new Map<string, number>();
  const failedAt = new Map<string, number>();
  const progressAt = new Map<string, number>();
  // A run's earliest build preparation in the window (prepare-worktree created or branch-exists). A completed run has progress but no preparation, so it is not here.
  const prepAt = new Map<string, number>();
  // Rows arrive newest first. Only a run's own notification identifies its owner.
  // Count a given stop reason at most once per failed run, even if the log repeats it.
  const t3Of = new Map<string, string>();
  const ownerRun = new Map<string, string>();
  const stopsOf = new Map<string, Set<string>>();
  for (const row of window.rows) {
    const utc = typeof row.utc === "string" ? Date.parse(row.utc) : NaN;
    const run = typeof row.run === "string" ? row.run : "";
    if (row.workflow !== "change" || !Number.isFinite(utc) || utc < since || utc > now || !run) continue;
    if (typeof row.t3_run === "string" && row.t3_run !== "" && !t3Of.has(run)) t3Of.set(run, row.t3_run);
    if (row.stage === "ask-owner" && row.outcome === "run-end-notified" && typeof row.threadId === "string" && row.threadId !== "" && !ownerRun.has(run)) ownerRun.set(run, row.threadId);
    if (row.stage === "repair-stop" && (row.outcome === "uncertain" || row.outcome === "churn")) {
      const reasons = stopsOf.get(run) ?? new Set<string>();
      reasons.add(row.outcome);
      stopsOf.set(run, reasons);
    }
    if (typeof row.item === "string" && row.item !== "" && !runItem.has(run)) runItem.set(run, row.item);
    runLast.set(run, Math.max(runLast.get(run) ?? -Infinity, utc));
    runStart.set(run, Math.min(runStart.get(run) ?? Infinity, utc));
    const terminal = row.stage === "end";
    if (terminal && row.outcome === "plan-failed") failedAt.set(run, Math.min(failedAt.get(run) ?? Infinity, utc));
    const prep = row.stage === "prepare-worktree" && (row.outcome === "created" || row.outcome === "branch-exists");
    if (prep) prepAt.set(run, Math.min(prepAt.get(run) ?? Infinity, utc));
    if (prep || (terminal && row.outcome === "completed")) {
      progressAt.set(run, Math.min(progressAt.get(run) ?? Infinity, utc));
    }
  }
  const groups = new Map<string, string[]>();
  for (const run of runLast.keys()) {
    const key = runItem.get(run) ?? `run:${run}`;
    groups.set(key, [...(groups.get(key) ?? []), run]);
  }
  const details: string[] = [];
  const items: RepeatItem[] = [];
  const clearedAt = new Map<string, number>();
  const held: string[] = [];
  const t3RunsOf: Record<string, string[]> = {}; // every item -> its episode's real T3 run ids, whatever its count. A saved flag keeps the gates of these ids while it stands (R4).
  for (const [key, runs] of groups) {
    // Only the latest run clears (#1576, R3). A run's progress clears the item only if no later-started run of the item had begun by the time of that progress, so a late progress row from an older run cannot clear.
    // The clearing run is the latest such run; the count is the plan failures of runs that started after it.
    const ordered = [...runs].sort((a, b) => (runStart.get(a) ?? 0) - (runStart.get(b) ?? 0));
    let clearRun: string | undefined;
    for (const run of ordered) {
      const progress = progressAt.get(run);
      if (progress === undefined) continue;
      const start = runStart.get(run) ?? 0;
      const laterStarts = ordered.map((o) => runStart.get(o) ?? 0).filter((s) => s > start);
      const nextStart = laterStarts.length > 0 ? Math.min(...laterStarts) : Infinity;
      if (progress < nextStart) clearRun = run;
    }
    const clearedProgress = clearRun === undefined ? undefined : progressAt.get(clearRun);
    if (clearedProgress !== undefined) clearedAt.set(key, clearedProgress);
    const clearStart = clearRun === undefined ? -Infinity : (runStart.get(clearRun) ?? -Infinity);
    const count = runs.filter((r) => failedAt.has(r) && (runStart.get(r) ?? -Infinity) > clearStart).length;
    // The unresolved episode's runs: those that started after the clearing progress. A run from before that progress belongs to a cleared episode and cannot hold the item.
    const episode = runs.filter((r) => (runStart.get(r) ?? -Infinity) > clearStart);
    // Collected whatever the count: a run with no failure of its own can open the gate that holds a saved flag once the failures have aged out.
    t3RunsOf[key] = episode.map((r) => t3Of.get(r)).filter((t): t is string => t !== undefined);
    if (count >= PLAN_REPEAT_MIN_FAILURES) {
      // R4: an open gate whose runId is one of the episode's T3 run ids holds the item quietly. An unrecorded hold is not a record, so it alerts like any other flag.
      if (heldAtGate(t3RunsOf[key], gateRuns) !== undefined) {
        held.push(key);
        continue;
      }
      // Count stops only for failed runs. Never substitute an earlier run's owner.
      const newest = [...runs].sort((a, b) => (runStart.get(b) ?? 0) - (runStart.get(a) ?? 0));
      const latestRun = newest[0] ?? "";
      const counted = newest.filter((r) => failedAt.has(r) && (runStart.get(r) ?? -Infinity) > clearStart);
      // The counted runs' stops, summed per reason: the notice reads "plan-failed x2, churn x1, uncertain x1". A run with no stop row adds nothing.
      const stops = new Map<string, number>();
      for (const r of counted) for (const reason of stopsOf.get(r) ?? []) stops.set(reason, (stops.get(reason) ?? 0) + 1);
      const reasons = [`plan-failed x${count}`, ...[...stops].sort(([a], [b]) => a.localeCompare(b)).map(([s, n]) => `${s} x${n}`)];
      const owner = ownerRun.get(latestRun) ?? "not recorded in the log";
      details.push(`plan-repeat ${key}: ${count} plan failures since progress`);
      items.push({ key, evidence: `${count}|${reasons.join(",")}`, count, reasons, latestRun, owner });
    }
  }
  // For the daily cohort: each run's build preparation in the window, with its item (empty when the window does not name one), and each run's item.
  const prepRuns = [...prepAt].map(([run, at]) => ({ run, item: runItem.get(run) ?? "", at }));
  return { flagged: details.length, sourceError: "", details, items, held, runItems: runItem, prepRuns, clearedAt, t3Runs: t3RunsOf };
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

// Read-modify-write of the delivery list in watchdog-alerted.json. Records older than a day are dropped unless still pending.
function mutateDeliveries(file: string, fn: (list: DeliveryRecord[]) => void): void {
  const alerted = readAlerted(file);
  const list = alerted.deliveries ?? [];
  fn(list);
  const now = watchdogNow();
  alerted.deliveries = list.filter((d) => d.outcome === "pending" || now - d.sentAt < DELIVERY_KEEP_MS);
  writeAlerted(file, alerted);
}

// Later scans: each pending send is read back. Not confirmed after 30 minutes: log readback-failed, count it, and retry once with a fresh marker.
async function readbackPass(found: Candidates): Promise<void> {
  const p = commonPaths();
  const now = watchdogNow();
  const pending = (readAlerted(p.alertedPath).deliveries ?? []).filter((d) => d.outcome === "pending");
  for (const d of pending) {
    // A settled record drops its full text: the retry below works from the copy this pass read.
    const set = (outcome: DeliveryRecord["outcome"]) => mutateDeliveries(p.alertedPath, (list) => {
      const row = list.find((x) => x.marker === d.marker);
      if (row) {
        row.outcome = outcome;
        row.body = "";
      }
    });
    const res = await readbackOnce(p.t3Bin, d);
    if (res === "confirmed") {
      set("confirmed");
      appendWorkflowLog("watchdog-hourly", "confirmed", `${d.kind} ${d.marker}`, { action: "watchdog-readback", kind: d.kind, destination: d.dest, marker: d.marker, attempt: d.attempt, anchor: d.anchor });
    } else if (now - d.sentAt >= READBACK_WAIT_MS) {
      set("readback-failed");
      // Every failed read-back counts once in readbackFailures, a card's own included. A card's is also counted apart (cardReadbackFailures, and cardNoticeFailures as a diagnostic), and only the rest can open a card.
      found.readbackFailures += 1;
      if (d.kind === "watchdog-alert") {
        found.cardReadbackFailures += 1;
        found.cardNoticeFailures += 1;
      }
      appendWorkflowLog("watchdog-hourly", "readback-failed", `${d.kind} not read back in its destination`, { action: "watchdog-readback", kind: d.kind, destination: d.dest, marker: d.marker, attempt: d.attempt, anchor: d.anchor, items: d.items ?? [] });
      // The one retry: a fresh marker and the same full text, in the same destination. Only a first attempt that kept its text retries; a second failure stays open.
      if (d.attempt === 1 && d.body !== "") await deliverNotice(d.kind, d.dest, d.body, 2, { items: d.items ?? [] });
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
// Before a suggested id is sent to, its own pre-send anchor is read into `anchors` (when read-back is on), so the thread the text lands on has its own boundary.
// The asked-for id gets no read here: its anchor is the `pre` that deliverNotice read before any send. Attempt 2 (the one retry) follows no suggestion: it stays at its saved destination.
// Exit 130 (Watchdog kinds only: `exits` is a map, not null): a direct send to the saved destination that exits 130 is noted in `exits`, and its stderr is replaced by a neutral line,
// so the shared client cannot read a suggested id from it and send again. deliverNotice decides whether the send was delivered, by one read-back. Other commands pass through unchanged.
// Every other command passes through to runIntentCommand unchanged.
type Exit130 = { code: number; stderr130: string };
function anchoredRunner(t3Bin: string, dest: string, attempt: number, readAnchors: boolean, anchors: Map<string, PreSend>, exits: Map<string, Exit130> | null): SendRunner {
  return async (bin: string, args: string[], opts: { timeout: number; input?: string }) => {
    const direct = args.length === 4 && args[0] === "thread" && args[1] === "send" && args[3] === "-";
    if (direct && args[2] !== dest) {
      if (attempt !== 1) return { code: 1, stdout: "", stderr: "a retry stays at its saved destination" };
      if (readAnchors) {
        let at: PreSend;
        try {
          at = await preSendAnchor(t3Bin, args[2]);
        } catch {
          at = { anchor: "unknown", runId: "", sha: "" };
        }
        anchors.set(args[2], at);
      }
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
const WATCHDOG_EXIT130_KINDS = new Set(["watchdog-alert", "liveness", "quiet", "plan-repeat", "main-escalation", "open-items"]);

// Every send is saved (a failed one at once, counted once by sweepDeliveries). `extra.items` names the flags or items the notice is about.
async function deliverNotice(kind: string, dest: string, text: string, attempt = 1, extra: { items?: string[] } = {}): Promise<SendResult> {
  const p = commonPaths();
  const readback = !watchdogCheckOff("STEWARD_WATCHDOG_READBACK");
  const w130 = WATCHDOG_EXIT130_KINDS.has(kind); // only Watchdog's own kinds read back a 130 exit
  // An empty destination (no Coordinator thread pinned) has no thread to read, and nothing is sent to it.
  const pre = readback && dest !== "" ? await preSendAnchor(p.t3Bin, dest) : null; // taken before the send, so the send cannot be its own anchor
  const marker = `wd-${kind}-${watchdogNow().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  const suffix = `\n\n[${marker}]`;
  let cutBody = text;
  let noticeCut = 0;
  let fullPath = "";
  if (text.length + suffix.length > NOTICE_CAP) {
    noticeCut = 1;
    const dir = path.join(path.dirname(LOG_PATH), "watchdog-notices");
    const full = path.join(dir, `${marker}.txt`);
    fullPath = full;
    try {
      fs.mkdirSync(dir, { recursive: true });
      fs.writeFileSync(full, text);
    } catch {
      // The cut notice still goes out; the full text is what could not be saved.
    }
    const tail = `\n[cut: ${text.length} characters; full text at ${full}]`;
    cutBody = text.slice(0, NOTICE_CAP - suffix.length - tail.length) + tail;
  }
  const sentAt = watchdogNow();
  // sendToThread sends through anchoredRunner: each suggested id gets its own anchor read before its send. A relay send names no direct id.
  const anchors = new Map<string, PreSend>();
  const exits = w130 ? new Map<string, Exit130>() : null;
  const inScan = scanActive; // read before the send: it says whether the scan that is running will count this send
  const runner = anchoredRunner(p.t3Bin, dest, attempt, pre !== null, anchors, exits);
  const sent: SendResult = dest === "" ? { ok: false, detail: "no Coordinator thread id; the notice was not sent", route: "direct" } : await sendToThread(runner, dest, `${cutBody}${suffix}`);
  // The thread the text landed on: a suggested id only when the send succeeded there. Its boundary is the anchor read for that thread before its own send. For `dest` that is `pre`, read before any send.
  // A relay send lands on `dest` and keeps the Coordinator's boundary. Without a boundary for the landed id the anchor is unknown, and the send fails closed.
  const landed = sent.ok && typeof sent.threadIdUsed === "string" && sent.threadIdUsed !== "" ? sent.threadIdUsed : dest;
  const boundary: PreSend | null = pre === null ? null : landed === dest ? pre : (anchors.get(landed) ?? null);
  const anchorKind: DeliveryAnchor = pre === null ? "off" : boundary === null ? "unknown" : boundary.anchor;
  const anchorRunId = boundary === null ? "" : boundary.runId;
  const anchorSha = boundary === null ? "" : boundary.sha;
  // Exit 130 on a direct send to the saved destination: the send may have been delivered. One read-back at that destination, after its own pre-send anchor, decides.
  // A failed read, an unknown or disabled anchor, or a marker that is not there yet all leave the send failed. Nothing is sent again.
  const exit130 = w130 && !sent.ok && sent.route === "direct" && exits?.get(dest)?.code === 130;
  let rb: "confirmed" | "pending" | "incomplete" | "off" = "off";
  if (exit130 && pre !== null) {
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
  const outcome: DeliveryRecord["outcome"] = confirmed ? "confirmed" : !res.ok ? "not-sent" : readback ? "pending" : "sent";
  mutateDeliveries(p.alertedPath, (list) => {
    list.push({ kind, dest: landed, marker, sentAt, attempt, outcome, anchor: anchorKind, anchorRunId, anchorSha, body: outcome === "pending" && attempt === 1 ? text : "", noticeCut, fullPath, counted: !inScan, cutCounted: false, items: extra.items ?? [], ...(exit130 ? { exitCode: 130, readback: rb } : {}) });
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
    items: extra.items ?? [],
    countedIn: inScan ? "scan" : "event",
    notifyFailures: failed,
    cardNoticeFailures: kind === "watchdog-alert" ? failed : 0,
    ...(exit130 ? { exitCode: 130, readback: rb, stderr130: exits?.get(dest)?.stderr130 ?? "" } : {}),
  });
  return res;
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
async function scanCandidates(now: number, paths: ReturnType<typeof watchdogPaths>, mainCheck: MainCheck): Promise<Candidates> {
  scanActive = true;
  try {
    return await scanCandidatesBody(now, paths, mainCheck);
  } finally {
    scanActive = false;
  }
}

async function scanCandidatesBody(now: number, p: ReturnType<typeof watchdogPaths>, mainCheck: MainCheck): Promise<Candidates> {
  scanNoticeCuts = 0;
  const cutoff = now - WATCHDOG_WINDOW_MS;
  const found = emptyCandidates();
  const alerted = readAlerted(p.alertedPath);
  const alertedBefore = JSON.stringify(alerted);
  // The saved repeat flags that are not held, after this scan's update (see the repeat block). The Main escalation at the end of the scan reads it.
  let standingRepeat: string[] = [];
  pruneFailures(alerted, now); // before the scans, outside every file check: a key with no log is pruned too, and a pruned key is not refreshed by the row that re-arms it
  const crash = (what: string, err: unknown) => {
    found.crashedRuns += 1;
    found.details.push(`${what}: ${String((err as Error).message ?? err).split("\n")[0]}`);
  };

  const alerts = await mainCheck(now, alerted.main);
  found.mainAlerts = alerts.length;
  found.details.push(...alerts);

  // 0b. read-back of earlier sends (Trust 2.2a, B1 receipts). The switch is read at every scan; off means no read-back and no retry.
  if (!watchdogCheckOff("STEWARD_WATCHDOG_READBACK")) {
    try {
      await readbackPass(found);
    } catch (err) {
      crash("read-back", err);
    }
  }

  // L6 and R4 share a single gate snapshot. Either check can run on its own.
  const livenessOn = !watchdogCheckOff("STEWARD_WATCHDOG_LIVENESS");
  const repeatOn = !watchdogCheckOff("STEWARD_WATCHDOG_PLAN_REPEAT");
  const gates = livenessOn || repeatOn ? readOpenGates(p.openItemsPath) : undefined;
  if (gates?.error) {
    found.sourceErrors += 1;
    found.details.push(`source-error open-gates: ${gates.error}`);
  }

  let ownerWaits: OwnerWaits | undefined;
  let liveStanding: string[] = [];
  const ledgerSrc = await ledgerWorkstreamsSource(p.ledgerBin);
  let state = "";
  let stateOk = true;
  try {
    state = fs.readFileSync(p.stateFile, "utf8");
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "ENOENT") {
      stateOk = false;
      found.sourceErrors++;
      found.details.push("source-error coordinator: cannot read STATE.md");
    }
  }
  const holds = holdSnapshot(ledgerSrc.rows ?? [], state, now, alerted.holdAnchor);
  // Prune all obsolete keys on a successful snapshot. A failed read cannot renew a hold.
  alerted.holdAnchor = stateOk && ledgerSrc.status !== "error" ? holds.anchors : { ...alerted.holdAnchor, ...holds.anchors };
  if (livenessOn && gates) {
    ownerWaits = await ledgerOpenOwnerRefs(p.ledgerBin, ledgerSrc);
    if (ledgerSrc.status === "ok") found.livenessSources += 1;
    found.sourceStatus = `ledger=${ledgerSrc.status}`;
    if (ledgerSrc.status === "error") {
      found.sourceErrors += 1;
      found.details.push(`source-error ledger: ${ledgerSrc.detail}`);
    }
    if (ledgerSrc.status === "ok") {
      const items = holds.items;
      found.livenessItems += items.length;
      try {
        // L6: the threads an open ask points at (a failed ask read adds nothing, so the scan still reads the rest).
        const asksRead = ownerWaits;
        if (asksRead.failed) {
          found.sourceErrors += 1;
          found.details.push("source-error ledger-asks: the open asks or workstreams could not be read; the wait check ran without them");
        }
        // L6: an item whose thread waits on an open gate's owner is waiting on the owner, not stalled. The gate's ownerThread joins the open asks.
        const askRefs = new Set<string>([...asksRead.refs, ...gates.owners]);
        // The Coordinator thread the notice goes to: the configured id keys the saved flag, and the delivery record names where the text landed.
        const coordinatorNow = readThreadId().threadId;
        const live = await ledgerLiveness(items, holds.heldItems, p, now, alerted, askRefs, coordinatorNow);
        liveStanding = live.open; // Only escalate flags this scan could verify.
        found.livenessFlagged = live.fresh.length;
        const freshWhy = new Map<string, string>();
        for (const id of live.fresh) {
          const kind = (alerted.liveness[id] ?? "").split("|")[0];
          const why = kind === "hold-expired" ? "its hold deadline has passed" : `no task or owner thread of its own is working or has logged in the last ${stallMinutes()} minutes`;
          freshWhy.set(id, why);
          found.details.push(`liveness ${kind} ${id}: ${why}`);
          appendWorkflowLog("watchdog-liveness", kind, id, { action: "watchdog-liveness", item: id, reason: why, detectMinutes: stallMinutes(), scanUtc: new Date(now).toISOString() });
        }
        // Trust 2.2a liveness false alert: activity logged inside the stall window before this episode's flag means the item was not stalled. Once per episode (liveFalse), and before the cleared rows below drop the episode.
        const scanIso = new Date(now).toISOString();
        for (const id of live.early) {
          const episode = alerted.liveSince[id];
          if (episode === undefined || alerted.liveFalse[id] === episode) continue;
          alerted.liveFalse[id] = episode;
          const countKey = `${scanIso.slice(0, 10)}|liveness-false`;
          alerted.dayCounts[countKey] = (alerted.dayCounts[countKey] ?? 0) + 1;
          appendWorkflowLog("watchdog-liveness", "false-alert", id, { action: "watchdog-liveness", item: id, reason: "activity logged before the alert, inside the stall window", detectMinutes: stallMinutes(), scanUtc: scanIso });
        }
        for (const id of live.cleared) {
          delete alerted.liveSince[id];
          delete alerted.mainEscalated[id];
          delete alerted.liveFalse[id];
          appendWorkflowLog("watchdog-liveness", "cleared", id, { action: "watchdog-liveness", item: id });
        }
        for (const e of live.errors) {
          found.sourceErrors += 1;
          found.details.push(`source-error ${e}`);
        }
        // L2-L3: a flag is first seen at one scan. Its Main escalation is made at the end of the scan, with the repeat flags, so one message covers both.
        const nowIso = new Date(now).toISOString();
        for (const id of live.open) if (alerted.liveSince[id] === undefined) alerted.liveSince[id] = nowIso;
        // One Coordinator notice per scan for the new or changed flags, each named with its reason. Each was marked when attempted (ledgerLiveness), so an unchanged tick sends nothing.
        if (live.fresh.length > 0) {
          const lines = live.fresh.map((id) => `- ${id}: ${freshWhy.get(id) ?? ""}`);
          await deliverNotice("liveness", coordinatorNow, `Watchdog liveness: ${live.fresh.length} new or changed flag(s).\n${lines.join("\n")}\nNothing was restarted, answered or sent to a busy owner.`, 1, { items: live.fresh });
        }
      } catch (err) {
        found.sourceErrors += 1;
        found.details.push(`source-error liveness: ${String((err as Error).message ?? err).split("\n")[0]}`);
      }
    }
  }

  // 0. repeat plan failures (Trust 2.2a). The switch is read at every scan; off means no repeat alert at all.
  // The daily rows due at this scan are built here and written after the save (see the end of this function).
  const dailyRows: { day: string; fields: Record<string, unknown> }[] = [];
  if (repeatOn && gates) {
    const repeat = planRepeatScan(now, gates.runs);
    // Until a read succeeds, the saved flags stand (an unreadable log keeps the saved list as it was), except a flag whose saved run ids hold an open gate: the same gate check runs on saved state. Once a read succeeds, the standing list is set after this scan's fresh flags are recorded.
    standingRepeat = Object.keys(alerted.repeat ?? {}).filter((k) => heldAtGate((alerted.repeatRuns ?? {})[k] ?? [], gates.runs) === undefined);
    // New or changed counts only: the saved count per item is compared, and a flag that clears is dropped from the saved list. An unreadable log keeps the saved list as it was.
    if (!repeat.sourceError) {
      markUnreadDays(alerted, now); // before anything is recorded: a first read or a read after a gap marks the days it did not cover
      const seen: Record<string, string> = alerted.repeat ?? {};
      const since: Record<string, string> = alerted.repeatSince ?? {};
      const main: Record<string, string> = alerted.repeatMain ?? {};
      const nowIso = new Date(now).toISOString();
      // R3-R5 (#1576): only qualifying progress clears a flag. The item's latest run must have reached preparation or completed, after the flag was first seen. A failure row that aged out of the window is not progress: the flag and its Main timer stand.
      const clearedAt = repeat.clearedAt ?? new Map<string, number>();
      for (const k of Object.keys(seen)) {
        const progress = clearedAt.get(k);
        const firstSeen = Date.parse(since[k] ?? "");
        if (progress === undefined || (Number.isFinite(firstSeen) && progress <= firstSeen)) continue;
        delete seen[k];
        delete since[k];
        delete main[k];
        for (const fk of Object.keys(alerted.falseAlerts ?? {})) if (fk.startsWith(`${k}|`)) delete alerted.falseAlerts?.[fk];
        appendWorkflowLog("watchdog-hourly", "cleared", k, { action: "plan-repeat", outcome: "cleared", item: k });
      }
      // Associations of flags that stopped standing (cleared by progress) go with them.
      const runsSaved: Record<string, string[]> = alerted.repeatRuns ?? {};
      for (const k of Object.keys(runsSaved)) if (seen[k] === undefined) delete runsSaved[k];
      // R4: an item's gate association is its saved T3 run ids plus this window's. This scan's ids are added to the saved ones, never in place of them, so a run that has left the six-hour read still holds its gate.
      const idsOf = (k: string): string[] => [...new Set([...(runsSaved[k] ?? []), ...(repeat.t3Runs?.[k] ?? [])])];
      // Held items (an open gate on any of those runs) are not flagged, so they neither alert nor count toward an escalation. They stay in the saved state. The gate check runs before an item is classified as new or changed.
      const flaggedNow = repeat.items ?? [];
      const fresh: RepeatItem[] = [];
      for (const it of flaggedNow) {
        if (heldAtGate(idsOf(it.key), gates.runs) !== undefined) continue;
        if (since[it.key] === undefined) {
          since[it.key] = nowIso; // R6-R9: first seen, for the two-hour escalation
          // Daily cohort: an item counts once per UTC day, at its first flag that day (kept until the day is reported).
          const cohortKey = `${nowIso.slice(0, 10)}|${it.key}`;
          if (alerted.cohort[cohortKey] === undefined) alerted.cohort[cohortKey] = nowIso;
        }
        // New, or more failures than the count last noticed. A count that falls (a failure row aged out) is not a change, so it is not noticed again.
        const savedEvidence = seen[it.key];
        const savedCount = savedEvidence === undefined ? NaN : Number(savedEvidence.split("|")[0]);
        if (savedEvidence === undefined || it.count > savedCount) fresh.push(it);
      }
      found.planRepeatNew += fresh.length;
      // Daily cohort: a run's build preparation counts for its item (attachPrep). A run whose item the window does not name yet waits in prepBuffer until it is known.
      for (const r of repeat.prepRuns ?? []) {
        if (r.item !== "") attachPrep(alerted, r.item, r.at);
        else if (alerted.prepBuffer[r.run] === undefined) alerted.prepBuffer[r.run] = new Date(r.at).toISOString();
      }
      for (const [run, item] of repeat.runItems ?? []) {
        const buffered = alerted.prepBuffer[run];
        if (buffered === undefined) continue;
        attachPrep(alerted, item, Date.parse(buffered));
        delete alerted.prepBuffer[run];
      }
      for (const run of Object.keys(alerted.prepBuffer)) if (now - Date.parse(alerted.prepBuffer[run]) > PREP_BUFFER_MS) delete alerted.prepBuffer[run];
      // Repeat false alert (Trust 2.2a): a standing item held by an open gate whose gate was first seen before its alert was a false alert. Once per alert episode.
      for (const k of Object.keys(seen)) {
        const gateAt = heldAtGate(idsOf(k), gates.runs);
        const episode = since[k] ?? "";
        const alertedAt = Date.parse(episode);
        if (gateAt !== undefined && Number.isFinite(alertedAt) && gateAt < alertedAt) recordFalseAlert(alerted, k, "gate-predates-alert", episode, nowIso);
      }
      alerted.repeat = seen;
      alerted.repeatSince = since;
      alerted.repeatMain = main;
      // Fresh flags are recorded before the standing list is read, so this scan's escalation and scan-row count include them.
      for (const it of fresh) seen[it.key] = it.evidence;
      // R4: each standing flag keeps every T3 run id of its episode (merged, never replaced). A failed or gated run that leaves the six-hour read keeps its association.
      for (const k of Object.keys(seen)) {
        const ids = idsOf(k);
        if (ids.length > 0) runsSaved[k] = ids;
      }
      alerted.repeatRuns = runsSaved;
      // A held item stays in the saved list but does not stand: it neither alerts nor escalates.
      const heldNow = new Set([...(repeat.held ?? []), ...Object.keys(seen).filter((k) => heldAtGate(runsSaved[k] ?? [], gates.runs) !== undefined)]);
      standingRepeat = Object.keys(seen).filter((k) => !heldNow.has(k));
      // R6: one Coordinator notice per new or changed flag, naming the six fields. A card answer never reaches this state.
      // Each is marked as attempted before the send, so an unchanged tick sends nothing. A failed send is counted once (sweepDeliveries), not sent again.
      if (fresh.length > 0) {
        const lines = fresh.map((it) => `- item ${it.key}; count ${it.count}; reasons ${it.reasons.join(", ")}; latest run ${it.latestRun}; owner ${it.owner}; next action: revise the plan input or the intent, or end it; do not start the same run again. If this item is a planned hold, say so: a hold with no open gate is not visible to the watchdog.`);
        await deliverNotice("plan-repeat", readThreadId().threadId, `Watchdog: repeated plan failures, ${fresh.length} new or changed.\n${lines.join("\n")}`, 1, { items: fresh.map((it) => it.key) });
      }
      // Trust 2.2a daily report: the due days are taken here (state pruned) and their rows written after the save, below.
      dailyRows.push(...takeDailyReports(alerted, now, nowIso));
      alerted.repeatScanAt = nowIso; // this read succeeded; the gap check above used the time before it
    }
    // The scan row's count of standing flags (held ones excluded). It counts flags whose failure rows have aged out of the window, and is set on the unreadable-log path too (the saved flags stand).
    found.planRepeatFlagged = standingRepeat.length;
    if (repeat.sourceError) found.sourceErrors += 1;
    found.details.push(...repeat.details);
  }

  // R6-R9: one Main escalation for the standing flags, open liveness and repeated plan failures, in one message. A flag is due once it has stood for two hours.
  // Standing flags together, five or more, make every unescalated one due, once per episode. A held item does not stand. Each flag is marked when its send is attempted,
  // so a failed send is counted once (sweepDeliveries) and is not sent again on every tick. The switches are read here: a switched-off check contributes no flags.
  const repeatStanding = repeatOn ? standingRepeat : [];
  if (!alerted.repeatMain) alerted.repeatMain = {};
  const mainRepeat = alerted.repeatMain;
  const mainLive = alerted.mainEscalated;
  const total = liveStanding.length + repeatStanding.length;
  if (total < 5) delete mainRepeat["__together"]; // the together escalation is once per episode of five or more
  const together = total >= 5 && mainRepeat["__together"] === undefined;
  const dueLive = liveStanding.filter((id) => mainLive[id] === undefined && (together || now - Date.parse(alerted.liveSince[id]) >= MAIN_ESCALATE_MS));
  const dueRepeat = repeatStanding.filter((k) => mainRepeat[k] === undefined && (together || now - Date.parse(alerted.repeatSince?.[k] ?? "") >= MAIN_ESCALATE_MS));
  if (dueLive.length + dueRepeat.length > 0) {
    const when = new Date(now).toISOString();
    const names = [...dueLive.map((id) => `${id} (liveness)`), ...dueRepeat.map((k) => `${k} (repeated plan failures)`)];
    const why = together ? `${total} flags stand together` : "flags unresolved for two hours or more";
    const text = `Watchdog escalation: ${why}: ${names.join(", ")}. The Coordinator was told when each was first flagged. Nothing was restarted, answered or sent to a busy owner.`;
    for (const id of dueLive) mainLive[id] = when;
    for (const k of dueRepeat) mainRepeat[k] = when;
    if (together) mainRepeat["__together"] = when;
    await deliverNotice("main-escalation", MAIN_THREAD_ID, text, 1, { items: [...dueLive, ...dueRepeat] });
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

  // 2. failures the workflows logged themselves, then vouch targets that keep ending without converging (churn).
  // `off` is set first, so an unreadable log can never turn it into `unavailable`.
  const churnOff = watchdogCheckOff("STEWARD_WATCHDOG_CHURN");
  if (churnOff) found.churnInfo = "off";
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
          if (row.outcome === "notify-thread-failed" || (row.stage === "ask-owner" && row.outcome === "notify-failed")) found.notifyFailures++;
          return `${row.workflow ?? "?"} ${row.stage ? row.stage + " " : ""}${row.outcome}`;
        },
        { alerted, prefix: "failure", repeatKey: failureKey },
      );
      found.workflowFailures = r.count;
      found.details.push(...r.details);
    }
    if (!churnOff) scanChurn(alerted, found, now); // after the block above, never inside it: a missing log is handled by scanChurn itself (no fault, keys cleared)
  } catch (err) {
    crash("cannot read workflows.jsonl", err);
    if (found.churnInfo === "") found.churnInfo = "unavailable";
  }

  // 3. live T3 workflow runs: a failed run is stuck and counted here. A paused run is an open item (processOpenItems), not counted here. If the list itself cannot be had, that is a crash.
  try {
    const text = p.t3ListFile ? fs.readFileSync(p.t3ListFile, "utf8") : await runText(p.t3Bin, ["workflow", "list", "--json"], { timeout: 5_000 });
    for (const detail of newStuckRuns(stuckRuns(text), alerted)) {
      found.crashedRuns += 1;
      found.details.push(detail);
    }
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
        if (!firstSight(alerted, `trace|${traceTime(row)}|${String((row as Record<string, unknown>).name ?? "")}|${String((row as Record<string, unknown>).spanId ?? "")}`, traceTime(row))) continue;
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

  pruneRows(alerted, cutoff);
  // Each failed send and each cut notice made since the last scan is counted once here (sweepDeliveries writes the count into the file first).
  const swept = sweepDeliveries(p.alertedPath);
  scanActive = false; // sends after this point are counted on their own log rows, not by a scan
  found.notifyFailures += swept.notify;
  found.cardNoticeFailures += swept.card;
  scanNoticeCuts += swept.cut;
  alerted.deliveries = readAlerted(p.alertedPath).deliveries; // the send and read-back records live in the file (deliverNotice and readbackPass write them there), so keep what they wrote
  let saved = true;
  if (JSON.stringify(alerted) !== alertedBefore) {
    const problem = writeAlerted(p.alertedPath, alerted);
    if (problem) {
      saved = false;
      found.details.push(`could not save ${path.basename(p.alertedPath)} (alerts may repeat): ${problem}`);
    }
  }
  // A reported thread that left the list: one row, after the drop is saved, so a thread leaves once (and the row is never written twice if the save fails and the drop repeats).
  if (saved) for (const l of found.quietLeft) appendWorkflowLog("watchdog-hourly", "left", `${l.reason}`, { action: "watchdog-quiet", threadId: l.threadId, msgId: l.msgId, reason: l.reason });
  // Trust 2.2a daily rows: written only once their state is saved, so a failed save writes none and the next scan builds them again.
  if (saved) for (const r of dailyRows) appendWorkflowLog("watchdog-hourly", "daily", r.day, { action: "plan-repeat", ...r.fields });
  return found;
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

function summarizeCandidates(c: Candidates): string {
  const parts = [
    c.mainAlerts ? c.details.slice(0, c.mainAlerts).join(", ") : "",
    c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? `${c.agentCheckErrors} agent-check errors in the last hour` : "",
    c.livenessFlagged ? `${c.livenessFlagged} new or changed liveness flags` : "",
    c.planRepeatNew ? `${c.planRepeatNew} new or changed repeat flags` : "",
    c.sourceErrors ? `${c.sourceErrors} source errors` : "",
    c.readbackFailures ? `${c.readbackFailures} unconfirmed deliveries` : "",
    c.workflowFailures ? `${c.workflowFailures} workflow failures` : "",
    c.crashedRuns ? `${c.crashedRuns} crashed runs` : "",
    c.traceErrors ? `${c.traceErrors} server trace errors` : "",
    c.planeSyncFailures ? `${c.planeSyncFailures} plane-sync sources failing twice in a row` : "",
    c.planeSyncStale ? `${c.planeSyncStale} stale plane-sync logs` : "",
    c.linksExpiring ? `${c.linksExpiring} T3 links within 5 days of expiry` : "",
    c.missedWakes ? `${c.missedWakes} missed scheduled wakes` : "",
    c.incompleteApprovals ? `${c.incompleteApprovals} schedule approvals missing approved_by or approved_at` : "",
    c.stalledThreads ? `${c.stalledThreads} stalled T3 threads` : "",
    c.threadCheckFailures ? `${c.threadCheckFailures} T3 thread check failures (the check could not read T3's state; not a stalled thread)` : "",
    c.orphanSubagents ? `${c.orphanSubagents} orphaned subagents` : "",
    c.stewardFaults ? `${c.stewardFaults} Kubernetes steward faults` : "",
    c.churnAlerts ? `${c.churnAlerts} churning workflow targets` : "",
  ].filter(Boolean);
  return `${parts.join(", ")} in the latest watchdog scan`;
}

// Asks the triage helper (a small decision-model call) what the signals mean. Any failure is a result, never a throw, and never reads as healthy.
async function runTriage(c: Candidates): Promise<{ ok: boolean; severity: string; summary: string; action: string; detail: string }> {
  const failed = (detail: string) => ({ ok: false, severity: "", summary: "", action: "", detail: detail.slice(0, 240) });
  try {
    const { triageBin } = commonPaths();
    const { mainAlerts: _mainAlerts, notifyFailures: _notifyFailures, threadCheckStreak: _threadCheckStreak, threadsInfo: _threadsInfo, stewardsInfo: _stewardsInfo, churnTargets: _churnTargets, churnInfo: _churnInfo, quietInfo: _quietInfo, quietThreads: _quietThreads, quietToJudge: _quietToJudge, quietItems: _quietItems, quietLeft: _quietLeft, planRepeatFlagged: _planRepeatFlagged, planRepeatNew: _planRepeatNew, sourceErrors: _sourceErrors, livenessFlagged: _livenessFlagged, waiverRefused: _waiverRefused, waiverNew: _waiverNew, readbackFailures: _readbackFailures, cardReadbackFailures: _cardReadbackFailures, cardNoticeFailures: _cardNoticeFailures, livenessSources: _livenessSources, livenessItems: _livenessItems, sourceStatus: _sourceStatus, ...forTriage } = c; // the triage helper takes the counts it knows and nothing else (the readiness lines and the standing churn count are for the scan row)
    const out = await runText(triageBin, ["triage"], { input: JSON.stringify({ ...forTriage, details: c.details.slice(0, MAX_DETAIL_LINES) }), timeout: 30_000 });
    const verdict = JSON.parse(out);
    if (!TRIAGE_SEVERITIES.includes(verdict?.severity) || !TRIAGE_ACTIONS.includes(verdict?.recommended_action) || typeof verdict?.summary !== "string" || !verdict.summary.trim()) {
      return failed("triage returned an unusable verdict");
    }
    return { ok: true, severity: verdict.severity, summary: verdict.summary.trim(), action: verdict.recommended_action, detail: "" };
  } catch (err) {
    return failed(`triage failed: ${String((err as Error).message ?? err).split("\n")[0]}`);
  }
}

export function noticeCuts(): number { return scanNoticeCuts; }
export { candidateCountOf, scanCandidates, scanThreadsProof, judgeQuiet, quietSteps, quietStepOf, watchdogNow, watchdogPaths, deliverNotice, pendingAsks, trackGatesNow, scanOwnIncompleteApproval, summarizeCandidates, runTriage };
