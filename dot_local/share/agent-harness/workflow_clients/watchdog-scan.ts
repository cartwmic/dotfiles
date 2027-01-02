import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { runCommand as runIntentCommand } from "../agent_check/intent-check.ts";
import type { RelayRead } from "./ask-owner.ts";
import { appendWorkflowRow, bareId, collectNotices, collectUpdate, deliverToThread, isRelayTarget, jobAt, readThreadId, relayReplyProblem, relayReplySql, sqlQuote, sqliteBin, t3DbPath } from "./ask-owner.ts";
import { planeItemBin } from "./plane-item.ts";
import { loadK8sStewards, stewardState } from "./k8s-stewards.ts";
import type { K8sStewardSpec, StewardState } from "./k8s-stewards.ts";
import { approvalsPath, scheduleApproval, scheduleApprovalNow, scheduleEntries, scheduleEntryNames, stewardHostname, readWatchdogEnv as watchdogEnvFile, isEnvSwitchOff as watchdogCheckOff } from "./schedule-approval.ts";
import { LOG_PATH, DAY_MS, DAILY_SLACK_MS, appendWorkflowLog, checkPath, runCommandResult, runStewardCheck, stewardCheckPath, lastLineOf, rowTime } from "./scheduled-runtime.ts";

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
  // The page of repeated failures has not come for more than 2 days (see scanMistakesPage).
  mistakesPageStale: number;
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
  // AGENT-506: delta of app-t3code.slice memory.events `high` hits since the last scan, consecutive >1000 streak, and Coordinator-only alert count.
  memoryLimitHits?: number;
  memoryEnded?: number;
  memoryLimitStreak?: number;
  memoryLimitAlerts: number;
  threadsInfo: string;
  stewardsInfo: string;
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
  requestAlerts?: number;
  // A new gap between merges (see mergeGapLine). Not a candidate: nothing stopped.
  mergeGap?: MergeGap;
  // The leads that stopped without an alarm and get a reminder after the scan (see scanLeads). Not a candidate.
  leadsToRemind: LeadStop[];
  circlesToTell: CircleAlert[];
  // Whether dotfiles-apply has registered install waiters for the watchdog to check/deliver. Not a candidate.
  hasInstallWaiters?: boolean;
}

export interface CircleAlert { threadId: string; line: string; at: number }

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
  return { main: [], sourceErrors: 0, agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, mistakesPageStale: 0, churnAlerts: 0, incompleteApprovals: 0, stalledThreads: 0, threadCheckFailures: 0, threadCheckStreak: 0, orphanSubagents: 0, stewardFaults: 0, memoryLimitAlerts: 0, threadsInfo: "", stewardsInfo: "", leadsToRemind: [], circlesToTell: [], details: [], stuck: [] };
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

const OPEN_ITEMS_TIMEOUT_MS = 60_000;

// Reads the open decision cards from `open-items --json` for scanRequests (returns undefined when open-items is unavailable or invalid).
async function readOpenDecisions(): Promise<DecisionRow[] | undefined> {
  const bin = process.env.WATCHDOG_OPEN_ITEMS_BIN || path.join(os.homedir(), ".local/bin/open-items");
  try {
    const res = await runIntentCommand(bin, ["--json"], { timeout: OPEN_ITEMS_TIMEOUT_MS });
    if (res.timedOut || (res.code !== 0 && res.code !== 2)) return undefined;
    const listed = JSON.parse(String(res.stdout));
    return Array.isArray(listed) ? (listed as DecisionRow[]) : undefined;
  } catch {
    return undefined;
  }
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
    planeSyncLog: process.env.PLANE_SYNC_LOG || path.join(path.dirname(LOG_PATH), "plane-sync.jsonl"),
    mistakesRuns: path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "mistakes-report", "runs.jsonl"),
    t3EnvListFile: process.env.WATCHDOG_T3_ENV_LIST_FILE || "",
    alertedPath: path.join(path.dirname(LOG_PATH), "watchdog-alerted.json"),
    t3Db: t3DbPath(),
    sqliteBin: sqliteBin(),
    kubectlBin: process.env.WATCHDOG_KUBECTL_BIN || "kubectl",
    opBin: process.env.WATCHDOG_OP_BIN || "op",
    agentsRegister: process.env.WATCHDOG_AGENTS_REGISTER || path.join(os.homedir(), ".local/share/agent-harness/agents.json"),
    // Paused-run open items (S1): the shared file, and two test seams for T3's paused-run list and decision-card list (a file instead of `t3 workflow ... --json`).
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
      if (err) reject(timedOut ? Object.assign(new Error(`${path.basename(bin)} timed out after ${opts.timeout} ms`), { timedOut: true }) : err); // a timeout settles when the killed child has really gone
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

function stuckRuns(rows: RunRow[]): RunRow[] {
  return rows.filter((r) => r.id && r.status === "failed");
}
const WORKFLOW_LIST_LIMIT = 50;
const WORKFLOW_LIST_TIMEOUT_MS = 5_000;
const WORKFLOW_LIST_QUERIES: readonly (readonly string[])[] = [
  ["workflow", "list", "--status", "running", "--json"],
  ["workflow", "list", "--status", "waiting", "--json"],
  ["workflow", "list", "--status", "paused", "--json"],
  ["workflow", "list", "--limit", String(WORKFLOW_LIST_LIMIT), "--json"],
];
function isRunTextTimeout(err: unknown): boolean {
  return err instanceof Error && (err as Error & { timedOut?: boolean }).timedOut === true;
}
async function runWorkflowListQuery(t3Bin: string, args: readonly string[]): Promise<string> {
  try {
    return await runText(t3Bin, [...args], { timeout: WORKFLOW_LIST_TIMEOUT_MS });
  } catch (err) {
    if (!isRunTextTimeout(err)) throw err;
    return await runText(t3Bin, [...args], { timeout: WORKFLOW_LIST_TIMEOUT_MS });
  }
}
export function mergeRuns(lists: readonly RunRow[][]): RunRow[] {
  const byId = new Map<string, RunRow>();
  for (const list of lists) for (const row of list) if (row.id && !byId.has(row.id)) byId.set(row.id, row);
  return [...byId.values()];
}
async function readWorkflowRuns(p: ReturnType<typeof watchdogPaths>): Promise<RunRow[]> {
  if (p.t3ListFile) return parseRuns(fs.readFileSync(p.t3ListFile, "utf8"));
  const texts = await Promise.all(WORKFLOW_LIST_QUERIES.map((args) => runWorkflowListQuery(p.t3Bin, args)));
  return mergeRuns(texts.map(parseRuns));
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
const GOOGLE_CHECK_FAILED = "google-check-failed"; // from .chezmoitemplates/caller_limits_command
// What makes two failure rows the same failure: workflow, stage, outcome and detail, with no time and no run. A row with no detail therefore matches every run of that workflow with the same stage and outcome.
// Two kinds are told to the Coordinator and have a name that lasts, so their detail (an error text, a count) is left out: a lost notice is its run and question, since each run waits on its own; a stuck clear is one thing.
export function failureKey(row: Record<string, unknown>): string {
  const what = isLostNotice(row) ? `${row.run ?? ""}|${row["ask"] ?? ""}` : row.outcome === CLEAR_STALLED ? "" : row.detail ?? "";
  return `${row.workflow ?? ""}|${row.stage ?? ""}|${row.outcome ?? ""}|${what}`;
}
function parseLogRow(line: string, required?: RegExp): Record<string, unknown> | undefined {
  if (required && !required.test(line) && !line.includes("\\u")) return;
  try {
    const row = JSON.parse(line);
    if (row && typeof row === "object" && !Array.isArray(row)) return row;
  } catch {
    return;
  }
}

async function* logRows(file: string, required: RegExp): AsyncGenerator<Record<string, unknown>> {
  const handle = await fs.promises.open(file, "r");
  try {
    const { size } = await handle.stat();
    if (!size) return;
    let pending = "";
    for await (const chunk of handle.createReadStream({ encoding: "utf8", end: size - 1, autoClose: false })) {
      const lines = (pending + chunk).split("\n");
      pending = lines.pop()!;
      for (const line of lines) {
        const row = parseLogRow(line, required);
        if (row) yield row;
      }
    }
    const last = parseLogRow(pending, required);
    if (last) yield last;
  } finally {
    await handle.close();
  }
}

// With `once`, a row already counted by an earlier scan (its key is in `alerted.rows`) is skipped, so the overlap between two scans does not count it twice.
async function scanJsonl(rows: AsyncIterable<Record<string, unknown>>, cutoff: number, isCandidate: (row: Record<string, unknown>) => boolean, describe: (row: Record<string, unknown>) => string, once?: { alerted: Alerted; prefix: string; repeatKey?: (row: Record<string, unknown>) => string }): Promise<{ count: number; details: string[] }> {
  const matches: Record<string, unknown>[] = [];
  for await (const row of rows) {
    if (rowTime(row) >= cutoff && isCandidate(row)) matches.push(row);
  }
  const details: string[] = [];
  for (const row of matches) {
    if (once && !firstSight(once.alerted, `${once.prefix}|${row.utc}|${failureKey(row)}`, rowTime(row))) continue;
    if (once?.repeatKey) {
      const key = `${once.prefix}|${once.repeatKey(row)}`;
      const seen = once.alerted.failures[key];
      once.alerted.failures[key] = String(seen === undefined ? rowTime(row) : Math.max(Number(seen) || 0, rowTime(row)));
      if (seen !== undefined) continue; // the same failure as one already alerted: refreshed, not counted
    }
    details.push(describe(row));
  }
  return { count: details.length, details };
}

async function scanWorkflowFailures(rows: AsyncIterable<Record<string, unknown>>, cutoff: number, alerted: Alerted, found: Candidates): Promise<void> {
  // The watchdog's own notice rows are left out: a notice it could not send must not become the next scan's alert, and that alert's notice another one, for ever.
  const own = (row: Record<string, unknown>) => row.workflow === "watchdog-hourly" && (row.stage === "ask-owner" || row.action === "watchdog-delivery");
  const r = await scanJsonl(
    rows,
    cutoff,
    (row) => typeof row.outcome === "string" && isWorkflowFailureOutcome(row.outcome) && !own(row) && !(row.recovery && isLostNotice(row)),
    (row) => {
      // Count a lost notice only when its workflow failure survives the same two-hour suppression.
      if (isLostNotice(row)) {
        found.notifyFailures++;
        const question = typeof row["ask"] === "string" ? `, question ${row["ask"]}` : "";
        found.stuck.push(`a notice was not delivered, so nobody knows what it said: ${row.workflow ?? "?"} run ${row.run ?? "?"}${question} (${row.outcome})`);
      }
      // The Coordinator's own clear keeps being skipped. This row exists only to say so.
      if (row.outcome === CLEAR_STALLED) found.stuck.push(`the Coordinator's scheduled clear is stuck: ${row.consecutiveSkips ?? "?"} skips in a row (last reason: ${row.reason ?? "?"})`);
      if (row.outcome === GOOGLE_CHECK_FAILED) found.stuck.push(`the check of what a Google chat may use is missing or broken on ${stewardHostname()}, so read-only jobs there may use every tool. Run dotfiles-apply there; the check is ~/.local/share/agent-harness/hooks/caller_limits.py`);
      if (row.outcome === RECORD_UNREADABLE && typeof row.conversation === "string") found.stuck.push(`our checks cannot tell which chat a Google conversation is on ${stewardHostname()}: ${row.conversation || "it gave no id"}. ${row.stopped ? "Google is fully stopped and the lookup is broken; if Main runs on Google, it is refused too. `pace-check release-next antigravity` lifts the stop. See" : "Such chats start, also when they are paused, and may use every tool, also when they are read-only jobs; only the homelab chat's machine refuses them every tool. Stop by hand what must not run, and see"} "Hooks and their chat" in ~/.local/share/agent-harness/README.md`);
      else if (row.outcome === RECORD_UNREADABLE) found.stuck.push(`new T3 threads are refused tools on ${stewardHostname()}, because the check of what a thread may use cannot read T3's record. The reason is in ~/.local/state/agent-harness/guard.jsonl there, in the lines with record-unreadable`);
      return `${row.workflow ?? "?"} ${row.stage ? row.stage + " " : ""}${row.outcome}`;
    },
    { alerted, prefix: "failure", repeatKey: failureKey },
  );
  found.workflowFailures = r.count;
  found.details.push(...r.details);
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
// `mistakesPage` (the time of the last page of repeated failures when its gap was told), `mistakesFirst` (when the watchdog first looked on a computer that has made no page), `wake` (workflow -> its last row's utc, or "never"), `link` (environment id -> the expiresAt alerted), `seen` (workflow -> when the watchdog first saw it approved with no row, the start of its grace),
// `approval` (schedule -> "incomplete" once alerted: it is enabled here but has no approved_by or approved_at), `runs` (T3 run id -> the `status|pauses|detail` it was alerted at: a failed run that stays failed is one
// alert, not one per scan), `rows` (a counted log row's key -> its time in ms: a row inside the overlap of two scans is counted once), `agentCheck` ("active" while an agent-check error episode, 5 or more in an hour, is alerted),
// `threads` (`<thread id>|<run id>` of a stalled thread, or "unavailable" while T3's state cannot be read -> the detail alerted), `orphans` (subagent id -> detail), `stewards` (`<steward>|<fault>`, or "cluster" while the cluster
// cannot be read -> the detail alerted), `failures` (a repeated workflow failure's key -> when it was last seen, in ms).
// A fault that clears removes its key, so the next one alerts again. The scan row is still logged on every scan.
interface Alerted {
  sourceErrors: Record<string, string>;
  // A check of this watchdog that does not work -> its error when it was told. Told once until the check works again.
  handoffs?: Record<string, Handoff>;
  requests: Record<string, string>;
  crashes: Record<string, string>;
  main: Record<string, string>;
  plane: Record<string, string>;
  planeStale: string;
  mistakesPage: string;
  mistakesFirst: string;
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
  circles: Record<string, string>;
  // Leads that were reminded (thread id -> the stop).
  leads: Record<string, LeadMark>;
  // Hold id -> first seen in ms.
  // released:state:<id> -> last observed release in ms, retained across later parks.
  holdAnchor: Record<string, string>;
  untold: Untold;
  // The allowance warning: when it last read, in ms, and the warnings already sent. Optional, so a state file from before it still loads.
  allowances?: AllowanceState;
  // The slot-open wake: newest settled lead timestamp, last allowance scan ms, per-model weekly room polarity from `lead-next`, and last woke pick key.
  slotWake?: SlotWakeState;
  // AGENT-506: app-t3code.slice cgroup memory.events `high` counter state across 10-minute scans.
  memoryLimit?: MemoryLimitState;
}
export interface AllowanceState { checkedAt: number; marks: Record<string, unknown> }
export interface SlotWakeState { lastSettledAt: string; lastAllowanceAt: number; lastModelRoom: Record<string, boolean>; lastPickKey: string; pendingTrigger: string }
export interface MemoryLimitState { lastHigh: number | null; streak: number; lastEnded?: number | null; boot?: string; guaranteeOff?: boolean }

function readAlerted(file: string): Alerted {
  const empty: Alerted = { sourceErrors: {}, requests: {}, crashes: {}, main: {}, holdAnchor: {}, plane: {}, planeStale: "", mistakesPage: "", mistakesFirst: "", wake: {}, link: {}, seen: {}, approval: {}, runs: {}, rows: {}, agentCheck: "", threads: {}, threadFailStreak: 0, orphans: {}, stewards: {}, failures: {}, circles: {}, leads: {}, untold: { main: [], stuck: [], marker: "" } };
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
    const memoryLimit: MemoryLimitState | undefined = raw.memoryLimit && typeof raw.memoryLimit === "object" && !Array.isArray(raw.memoryLimit)
      ? {
          lastHigh: typeof raw.memoryLimit.lastHigh === "number" && Number.isFinite(raw.memoryLimit.lastHigh) && raw.memoryLimit.lastHigh >= 0 ? raw.memoryLimit.lastHigh : null,
          streak: Number.isInteger(raw.memoryLimit.streak) && raw.memoryLimit.streak >= 0 ? raw.memoryLimit.streak : 0,
          lastEnded: Number.isInteger(raw.memoryLimit.lastEnded) && raw.memoryLimit.lastEnded >= 0 ? raw.memoryLimit.lastEnded : null,
          boot: typeof raw.memoryLimit.boot === "string" ? raw.memoryLimit.boot : undefined,
          guaranteeOff: raw.memoryLimit.guaranteeOff === true,
        }
      : undefined;
    return { ...(raw.allowances ? { allowances: raw.allowances } : {}), ...(raw.slotWake ? { slotWake: raw.slotWake } : {}), ...(memoryLimit ? { memoryLimit } : {}), untold, sourceErrors: map(raw.sourceErrors), handoffs: raw.handoffs, requests: map(raw.requests), crashes: map(raw.crashes), main: map(raw.main), holdAnchor: map(raw.holdAnchor), plane: map(raw.plane), planeStale: typeof raw.planeStale === "string" ? raw.planeStale : "", mistakesPage: typeof raw.mistakesPage === "string" ? raw.mistakesPage : "", mistakesFirst: typeof raw.mistakesFirst === "string" ? raw.mistakesFirst : "", wake: map(raw.wake), link: map(raw.link), seen: map(raw.seen), approval: map(raw.approval), runs: map(raw.runs), rows: map(raw.rows), agentCheck: typeof raw.agentCheck === "string" ? raw.agentCheck : "", threads: map(raw.threads), threadFailStreak: Number.isInteger(raw.threadFailStreak) && raw.threadFailStreak >= 0 ? raw.threadFailStreak : 0, orphans: map(raw.orphans), stewards: map(raw.stewards), failures: map(raw.failures), circles: map(raw.circles), leads: leadMarks(raw.leads)};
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
export function readSlotWakeState(): SlotWakeState {
  const raw = readAlerted(commonPaths().alertedPath).slotWake;
  const room: Record<string, boolean> = {};
  if (raw?.lastModelRoom && typeof raw.lastModelRoom === "object" && !Array.isArray(raw.lastModelRoom)) {
    for (const [k, v] of Object.entries(raw.lastModelRoom)) if (typeof v === "boolean") room[k] = v;
  }
  return {
    lastSettledAt: typeof raw?.lastSettledAt === "string" ? raw.lastSettledAt : "",
    lastAllowanceAt: Number(raw?.lastAllowanceAt) || 0,
    lastModelRoom: room,
    lastPickKey: typeof raw?.lastPickKey === "string" ? raw.lastPickKey : "",
    pendingTrigger: typeof raw?.pendingTrigger === "string" ? raw.pendingTrigger : "",
  };
}
export function saveSlotWakeState(state: SlotWakeState): void {
  updateAlerted((saved) => { saved.slotWake = state; });
}

// Reads the state file, changes it and writes it back.
function updateAlerted(change: (saved: Alerted) => void): void {
  const file = commonPaths().alertedPath;
  const saved = readAlerted(file);
  change(saved);
  writeAlerted(file, saved);
}

function takeUntold(alerted: Alerted, found: Candidates, held: Set<string>): void {
  const pending = alerted.untold.stuck.filter(line => {
    const lead = LEAD_LINE.exec(line)?.[1];
    const thread = lead ?? /^stalled thread (\S+) /.exec(line)?.[1];
    if (!thread || !held.has(thread)) return true;
    if (lead && alerted.leads[lead]) alerted.leads[lead].told = false;
    if (!lead) {
      for (const key of Object.keys(alerted.threads)) {
        if (key.startsWith(thread + "|")) delete alerted.threads[key];
      }
    }
    return false;
  });
  found.main.push(...alerted.untold.main);
  found.stuck.unshift(...pending);
  found.details.unshift(...pending);
  found.carriedOver = pending.length;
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

const ROUTINE_WATCHDOG_RE = /^(Check for a lead or a named wait|nothing has merged in dotfiles since)\b/;

// Sends that message. Its lines go from the state file only when it was delivered, so any other end leaves them for the next scan.
async function tellCoordinator(main: string[], stuck: string[], gap?: MergeGap): Promise<boolean> {
  const all = gap ? [...stuck, gap.line] : stuck;
  const text = faultNotice(main, all);
  const allRoutine = main.length === 0 && all.length > 0 && all.every((line) => ROUTINE_WATCHDOG_RE.test(line));
  const markDone = (saved: Alerted) => {
    markTold(saved, { main, stuck });
    if (gap) markMergeGapTold(saved, gap);
  };
  if (allRoutine && collectNotices() && await collectUpdate(runIntentCommand, "coordinator", text)) {
    updateAlerted(markDone);
    appendWorkflowLog("watchdog-hourly", "sent", "stuck-work queued", { action: "watchdog-delivery", kind: "stuck-work", route: "routine", state: "delivered", destination: readThreadId().threadId, items: all, notifyFailures: 0 });
    return true;
  }
  const sent = await deliverNotice("stuck-work", readThreadId().threadId, text, {
    items: [...main, ...all],
    marker: readAlerted(commonPaths().alertedPath).untold.marker,
    told: markDone,
  });
  // Its row counts what the Coordinator was told, and the check for dropped requests holds such a lead back: so it is written now, not when the scan found the lead.
  if (sent.ok) for (const [, threadId, minutes] of all.map((line) => LEAD_LINE.exec(line) ?? [])) {
    if (threadId) appendWorkflowLog("watchdog-hourly", "told-coordinator", "", { action: "watchdog-lead", threadId, minutes: Number(minutes) });
  }
  return sent.ok;
}

// The scan's last write. The lines that another scan added since this one started (`before`) are kept: nobody else holds them if that scan stopped.
function saveScan(file: string, alerted: Alerted, before: string, found: Candidates): string {
  const start = (JSON.parse(before) as Alerted).untold; // `found` already has the lines this scan started with
  const { untold: saved } = readAlerted(file);
  const stuckNow = [...found.stuck, ...found.circlesToTell.map((c) => c.line)];
  const main = [...new Set([...found.main, ...saved.main.filter((line) => !start.main.includes(line))])];
  const stuck = [...new Set([...stuckNow, ...saved.stuck.filter((line) => !start.stuck.includes(line))])];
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
      const row = parseLogRow(line);
      if (row) rows.push(row);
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

// The page of repeated failures, which comes every day. A job that runs and makes no page is no missed wake. The report's own record has every page, also one that somebody made by hand.
const MISTAKES_PAGE_JOB = "steward-retro-mistakes-report";
const MISTAKES_PAGE_MAX_AGE_MS = 2 * DAY_MS + 3 * 3_600_000; // the third day's page may still be in the making, also when the clocks went back
// One gap is told once: `mistakesPage` is the page it was told for, and a newer page starts a new two days. Only the host of the job looks, also while the job is switched off: a page that nobody switched on again is the gap that nobody saw from 16 November to 23 December 2026.
function scanMistakesPage(file: string, now: number, alerted: Alerted, found: Candidates): void {
  const { ok, reason } = scheduleApprovalNow(MISTAKES_PAGE_JOB);
  if (!ok && reason !== "disabled") return;
  const pages = (fs.existsSync(file) ? readJsonlRows(file) : []).filter((row) => row.published === true).map((row) => Date.parse(String(row.at))).filter((at) => !Number.isNaN(at));
  // A computer that has made none yet, as after the job moved there: its two days start at the first look.
  if (!pages.length) alerted.mistakesFirst ||= new Date(now).toISOString();
  const last = pages.length ? new Date(Math.max(...pages)).toISOString() : alerted.mistakesFirst;
  if (now - Date.parse(last) <= MISTAKES_PAGE_MAX_AGE_MS) alerted.mistakesPage = "";
  else if (alerted.mistakesPage !== last) {
    alerted.mistakesPage = last;
    found.mistakesPageStale += 1;
    noteStuck(found, `the page of repeated failures (${MISTAKES_PAGE_JOB}) has not come for more than 2 days: ${pages.length ? "the last one came on" : "none came from this computer since"} ${last.slice(0, 10)}${ok ? "; its rows in ~/.local/state/agent-ops/workflows.jsonl say why" : ", and its schedule is switched off"}`);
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
  for (const { name, lines } of scheduleEntries(raw)) {
    const block = lines.join("\n");
    if (name === "watchdog-hourly" || !/^    kind: t3-workflow(?:\s+#.*|\s*)$/m.test(block)) continue;
    const interval = /^    schedule:\s*["']?every (\d+) (minutes|hours)\b/m.exec(block);
    const everyMs = interval ? Number(interval[1]) * (interval[2] === "hours" ? 3_600_000 : 60_000) : undefined;
    const dailyAt = /^    schedule:\s*["']?daily (\d\d:\d\d)["']?\s*$/m.exec(block)?.[1];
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
async function scanMissedWakes(now: number, alerted: Alerted, found: Candidates, starts?: Map<string, number>): Promise<void> {
  let raw: string;
  try {
    raw = fs.readFileSync(approvalsPath(), "utf8");
  } catch {
    return; // no approvals file: nothing is approved here
  }
  const host = stewardHostname();
  const entries = scheduleEntryNames(raw);
  const periods = wakePeriods(raw);
  // The job of the page of repeated failures has its own warning, also for a day it did not start (scanMistakesPage): one gap is told once.
  const names = entries.filter((n) => periods.has(n) && n !== MISTAKES_PAGE_JOB && scheduleApproval(raw, n, host).ok);
  // An entry that is enabled on this host but lacks approved_by/approved_at is refused by every reader (workflow, plane-sync, qmd-refresh), so it would drop out of `names` without a word:
  // it is alerted here, once, and the alert clears when the entry is completed (or switched off).
  scanIncompleteApprovals(raw, host, entries, alerted, found);
  const last: Record<string, number> = {};
  if (fs.existsSync(LOG_PATH)) {
    for await (const row of logRows(LOG_PATH, /"workflow"/)) {
      const at = rowTime(row);
      if (typeof row.workflow === "string" && !isByWatchdog(row) && at > (last[row.workflow] ?? 0)) last[row.workflow] = at;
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
async function scanOwnIncompleteApproval(): Promise<Candidates> {
  const found = emptyCandidates();
  const file = commonPaths().alertedPath;
  const alerted = readAlerted(file);
  const before = JSON.stringify(alerted);
  takeUntold(alerted, found, await readPaceHeld());
  try {
    const raw = fs.readFileSync(approvalsPath(), "utf8");
    const entries = scheduleEntryNames(raw);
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
const ORPHAN_SUBAGENTS_SQL = (mins: number) => `WITH running AS MATERIALIZED (
  SELECT rowid AS id FROM orchestration_v2_projection_subagents WHERE status = 'running'
)
SELECT s.subagent_id, s.origin, s.thread_id AS parent_thread_id, s.child_thread_id, ${ageMin(ORPHAN_LAST_TOUCH)} AS age_min,
  CASE WHEN s.child_thread_id IS NULL OR EXISTS (SELECT 1 FROM orchestration_v2_projection_runs cr WHERE cr.thread_id = s.child_thread_id AND cr.completed_at IS NULL AND cr.status IN ('queued','preparing','starting','running','waiting')) THEN 1 ELSE 0 END AS child_open
FROM running CROSS JOIN orchestration_v2_projection_subagents s ON s.rowid = running.id
LEFT JOIN orchestration_v2_projection_threads ct ON ct.thread_id = s.child_thread_id
WHERE s.thread_id NOT LIKE 'workflow:%'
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
    const notices: Record<string, unknown>[] = [];
    if (fs.existsSync(LOG_PATH)) {
      for await (const row of logRows(LOG_PATH, /"ask-owner"/)) if (row.stage === "ask-owner") notices.push(row);
    }
    for (const [nonce, { row }] of foldQueuedRelays(notices).open) {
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
      appendWorkflowRow({ workflow, run, stage, outcome: settledAs, recovery: row.recovery, ...(runOutcome === undefined ? { ["ask"]: row["ask"] } : { runOutcome }), route, nonce, waitMs, ...BY_WATCHDOG, ...(detail ? { detail: detail.slice(0, 300) } : {}) });
    }
    if (!unreadable) return;
    const queued = lookAtLog();
    return relayFaultDue(queued) ? { reason: unreadable, open: [...queued.open.keys()] } : undefined;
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
  if (stewardHostname() !== "omarchy") return "skipped: only omarchy scans Kubernetes stewards";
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

// ---- Leads that stopped without an alarm ----
// A lead sets an alarm in T3 before it stops (its rules say how). One that stopped 45 minutes ago with an open chat and no alarm is reminded once; when it still has none 45 minutes after that, the Coordinator gets
// one line. Then nothing is said about it until a message that is not the reminder reaches it. No model runs, and no message text leaves the query.
const LEAD_WAIT_MS = 45 * 60_000;
const LEAD_MARKER = "wd-no-alarm-";
const RUN_AND_WAKE_TAIL_BYTES = 8 * 1024 * 1024;
const THREAD_ID_RE = /^[A-Za-z0-9:_.-]+$/;
// `stop` is the time of the newest message before the stop that is not the reminder. `told`: the Coordinator has its line.
// The line about such a lead, as leadLine writes it: its thread and the minutes.
const LEAD_LINE = /^lead (\S+) ".*" has been idle for (\d+) min with an open chat, and set no alarm/;
const leadLine = ({ threadId, minutes }: LeadStop, title = ""): string => `lead ${threadId} "${title}" has been idle for ${minutes} min with an open chat, and set no alarm after a reminder`;
interface LeadMark { checkHold?: boolean; completion?: number; stop: string; remindedAt: number; told: boolean }
interface LeadStop { threadId: string; stop: string; minutes: number; repeat?: string }
interface LeadRow { thread_id: string; title: string; stop: string; ended: string; pinned?: number; child?: number; excused: number; repeat?: string }

function leadMarks(v: unknown): Record<string, LeadMark> {
  const out: Record<string, LeadMark> = {};
  if (v && typeof v === "object" && !Array.isArray(v)) {
    for (const [id, x] of Object.entries(v as Record<string, any>)) if (typeof x?.stop === "string" && Number.isFinite(x.remindedAt)) out[id] = { checkHold: x.checkHold === true, completion: Number(x.completion) || 0, stop: x.stop, remindedAt: x.remindedAt, told: x.told === true };
  }
  return out;
}

// True for a thread `t` that is snoozed or at work, or that something will wake: a watched pull request, a scheduled task, an open card or workflow run that answers into it, a running helper, a launched thread, or a
// command in the background (T3 ends the others when it releases an idle session). T3's store does not say whether a launched thread was asked for a finish notice, so each one in its first run counts; when that run
// ends without a notice, the lead is reminded then.
const WILL_WAKE_SQL = (nowIso: string, helperSince: string) => `(COALESCE(json_extract(t.payload_json,'$.snoozedUntil') > ${sqlQuote(nowIso)}, 0)
  OR EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND ${OPEN_RUN_SQL} AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_messages m WHERE m.run_id = r.run_id AND json_type(m.payload_json,'$.idleCompaction') IS NOT NULL))
  OR EXISTS (SELECT 1 FROM json_each(t.payload_json,'$.pullRequests') pr WHERE json_type(pr.value,'$.watch') = 'object' AND COALESCE(json_extract(pr.value,'$.snapshot.state'),'open') = 'open'
    AND COALESCE(json_extract(pr.value,'$.watch.checksPending'), json_extract(pr.value,'$.snapshot.checksState') = 'pending', 1))
  OR EXISTS (SELECT 1 FROM scheduled_tasks s WHERE s.thread_id = t.thread_id AND s.enabled = 1)
  OR EXISTS (SELECT 1 FROM workflow_runs w WHERE w.ended_at IS NULL AND t.thread_id IN (json_extract(w.input_json,'$.replyThreadId'), json_extract(w.input_json,'$.notifyThreadId'))
    AND NOT EXISTS (SELECT 1 FROM workflow_steps a WHERE a.run_id = w.run_id AND a.name = 'log-answered' AND a.status = 'completed'))
  OR EXISTS (SELECT 1 FROM orchestration_v2_projection_subagents s WHERE s.thread_id = t.thread_id AND s.status = 'running'
    AND (EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.thread_id = s.child_thread_id AND ${OPEN_RUN_SQL}) OR (s.child_thread_id IS NULL AND s.updated_at >= ${sqlQuote(helperSince)})))
  OR EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.ordinal = 1 AND ${OPEN_RUN_SQL}
    AND (SELECT json_extract(m.payload_json,'$.senderThreadId') FROM orchestration_v2_projection_messages m WHERE m.thread_id = r.thread_id AND m.role = 'user' ORDER BY m.created_at LIMIT 1) = t.thread_id)
  OR EXISTS (SELECT 1 FROM orchestration_v2_projection_provider_threads p, json_each(p.payload_json,'$.pendingBackgroundTasks') WHERE p.provider_thread_id = json_extract(t.payload_json,'$.activeProviderThreadId')))`;

function nonLeadThreads() {
  return new Set([bareId(MAIN_THREAD_ID), bareId(readThreadId().threadId)]);
}

const sameWatch = (event: string) => ["number","repository","host","watch.startedAt","watch.headSha"]
  .map(field => `json_extract(${event}.payload_json,'$.${field}') = json_extract(pr.value,'$.${field}')`).join(" AND ");

const finishedRepeatSql = (nowIso: string) => `SELECT group_concat(json_extract(pr.value,'$.number') || ':' || e.sequence ORDER BY e.sequence)
  FROM json_each(t.payload_json,'$.pullRequests') pr CROSS JOIN orchestration_events e ON e.stream_id = t.thread_id
  WHERE COALESCE(json_extract(t.payload_json,'$.snoozedUntil') > ${sqlQuote(nowIso)}, 0) = 0
    AND json_extract(pr.value,'$.snapshot.state') = 'open'
    AND json_extract(pr.value,'$.snapshot.checksState') IN ('passing','failing')
    AND json_extract(pr.value,'$.watch.checksPending') = 0
    AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND ${OPEN_RUN_SQL})
    AND e.application_event_version = 2 AND e.aggregate_kind = 'thread'
    AND e.sequence > COALESCE((SELECT MAX(sequence) FROM orchestration_events INDEXED BY orchestration_events_v2_run_updated_idx
      WHERE application_event_version = 2 AND aggregate_kind = 'thread' AND stream_id = t.thread_id AND event_type = 'run.updated'
        AND COALESCE(json_extract(payload_json,'$.status'),'running') NOT IN ('completed','failed','cancelled','interrupted')), 0)
    AND e.event_type = 'thread.pull-request-link-updated' AND ${sameWatch("e")}
    AND json_extract(e.payload_json,'$.watch.checksPending') = 0
    AND json_extract(e.payload_json,'$.snapshot.checksState') IN ('passing','failing')
    AND EXISTS (
      SELECT 1 FROM orchestration_events prev
      WHERE prev.stream_id = t.thread_id AND prev.application_event_version = 2 AND prev.aggregate_kind = 'thread'
        AND prev.event_type = 'thread.pull-request-link-updated' AND prev.sequence < e.sequence AND ${sameWatch("prev")}
        AND json_extract(prev.payload_json,'$.watch.checksPending') = 1
        AND json_array_length(prev.payload_json,'$.watch.passedChecks') > 0
        AND NOT EXISTS (
          SELECT 1 FROM orchestration_events mid
          WHERE mid.stream_id = t.thread_id AND mid.application_event_version = 2 AND mid.aggregate_kind = 'thread'
            AND mid.event_type = 'thread.pull-request-link-updated' AND mid.sequence > prev.sequence AND mid.sequence < e.sequence AND ${sameWatch("mid")}
            AND json_extract(mid.payload_json,'$.watch.checksPending') = 0
            AND json_extract(mid.payload_json,'$.snapshot.checksState') IN ('passing','failing')
        )
    )`;

const LEADS_SQL = (nowIso: string, helperSince: string, assigned: Set<string>, only?: string) => `SELECT t.thread_id, t.title AS title,
  (SELECT m.created_at FROM orchestration_v2_projection_messages m WHERE m.thread_id = t.thread_id AND m.role = 'user' AND instr(json_extract(m.payload_json,'$.text'),'[${LEAD_MARKER}') = 0 AND json_type(m.payload_json,'$.idleCompaction') IS NULL ORDER BY m.created_at DESC LIMIT 1) AS stop,
  (SELECT MAX(c) FROM (
    SELECT (SELECT r.completed_at FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND r.status <> 'queued' AND NOT (r.status = 'cancelled' AND json_extract(r.payload_json, '$.startedAt') IS NULL) AND (r.completed_at IS NULL) = 0 AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_messages m WHERE m.run_id = r.run_id AND json_type(m.payload_json,'$.idleCompaction') IS NOT NULL) ORDER BY r.completed_at DESC, r.ordinal DESC, r.run_id DESC LIMIT 1) AS c
    UNION ALL
    SELECT MAX(r.completed_at) AS c FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND r.status IN ('queued', 'cancelled') AND (r.status = 'queued' OR json_extract(r.payload_json, '$.startedAt') IS NULL) AND r.completed_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_messages m WHERE m.run_id = r.run_id AND json_type(m.payload_json,'$.idleCompaction') IS NOT NULL)
  )) AS ended,
  json_extract(t.payload_json,'$.pinnedAt') IS NOT NULL AS pinned,
  json_extract(t.payload_json,'$.lineage.relationshipToParent') IS NOT NULL AS child,
  (${finishedRepeatSql(nowIso)}) AS repeat,
  ${WILL_WAKE_SQL(nowIso, helperSince)} AS excused
FROM orchestration_v2_projection_threads t
WHERE t.archived_at IS NULL AND t.deleted_at IS NULL AND t.thread_id NOT LIKE 'workflow:%'
  AND (CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json,'$.settledAt') END) IS NULL
  ${only ? `AND t.thread_id = ${sqlQuote(only)}` : ""}
  AND (t.thread_id IN (${[...assigned].map(sqlQuote).join(",") || "NULL"})
    OR ((CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json,'$.lineage.relationshipToParent') END) IS NULL
      AND (SELECT json_extract(m.payload_json,'$.text') FROM orchestration_v2_projection_messages m WHERE m.thread_id = t.thread_id AND m.role = 'user' ORDER BY m.created_at LIMIT 1) LIKE 'Seat: Lead%'))
  AND json_extract(t.payload_json,'$.handoff.state') IS NOT 'departed';`;

// The leads to remind and the ones the Coordinator is told about. It forgets the leads that are not open any more.
export function dueLeads(rows: LeadRow[], marks: Record<string, LeadMark>, now: number, complete = true): { remind: LeadStop[]; tell: LeadStop[] } {
  if (complete) {
    const open = new Set(rows.map((r) => r.thread_id));
    for (const id of Object.keys(marks)) if (!open.has(id)) delete marks[id];
  }
  const due: { remind: LeadStop[]; tell: LeadStop[] } = { remind: [], tell: [] };
  for (const { thread_id: threadId, stop, ended, excused, repeat } of rows) {
    const at = Date.parse(ended);
    if (excused || !at) continue;
    const mark = marks[threadId]?.stop === stop ? marks[threadId] : undefined;
    if (repeat) {
      const unseen = repeat.split(",").filter(pair => Number(pair.split(":")[1]) > (marks[threadId]?.completion ?? 0));
      if (unseen.length) {
        due.remind.push({ threadId, stop, repeat: unseen.join(","), minutes: Math.floor((now - at) / 60_000) });
        continue;
      }
    }
    if (mark?.told || now - Math.max(at, mark?.remindedAt ?? 0) < LEAD_WAIT_MS) continue;
    due[mark ? "tell" : "remind"].push({ threadId, stop, minutes: Math.floor((now - at) / 60_000) });
  }
  return due;
}

// The threads with a run-and-wake job that still runs: its end wakes them.
async function threadsWithJobs(): Promise<Set<unknown>> {
  const file = path.join(path.dirname(LOG_PATH), "../run-and-wake/log.jsonl");
  const open = new Map<unknown, Record<string, unknown>>();
  for (const row of fs.existsSync(file) ? readJsonlRows(file, RUN_AND_WAKE_TAIL_BYTES) : []) {
    if (row.event === "start") open.set(row.job, row);
    else if (row.event === "end") open.delete(row.job);
  }
  const working = new Set<unknown>();
  for (const { pid, pid_start, thread, boot } of open.values()) {
    if (typeof pid !== "number" || !Number.isSafeInteger(pid) || pid <= 0) continue;
    try {
      // Match run-and-wake's process start stamp so a reused pid cannot silence a reminder.
      if (boot && boot !== fs.readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim()) continue;
      if (pid_start == null) {
        process.kill(pid, 0);
      } else if (process.platform === "linux") {
        const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
        const fields = stat.slice(stat.lastIndexOf(")") + 2).split(" ");
        if (fields[0] === "Z" || fields[19] !== pid_start) continue;
      } else if ((await runText("ps", ["-o", "lstart=", "-p", String(pid)], { timeout: 10000 })).trim() !== pid_start) {
        continue;
      }
      working.add(thread);
    } catch {
      // The job may have exited since the start row was read.
    }
  }
  return working;
}

async function readPaceHeld(): Promise<Set<string>> {
  const bin = process.env.WATCHDOG_PACE_CHECK_BIN || path.join(os.homedir(), ".local/share/blood/bin/pace-check");
  if (!fs.existsSync(bin)) return new Set();
  const stateHome = path.resolve(path.dirname(LOG_PATH), "..");
  const r = await runCommandResult(bin, ["list", "--json"], { timeout: 10_000, env: { ...process.env, PATH: checkPath(), XDG_STATE_HOME: stateHome } });
  if (r.code !== 0) return new Set();
  try {
    const parsed = JSON.parse(r.stdout) as { off?: unknown; held?: Array<{ thread?: unknown }> };
    if (parsed.off === true) return new Set();
    return new Set((parsed.held ?? []).map((h) => h.thread).filter((t): t is string => typeof t === "string" && t.length > 0));
  } catch {
    return new Set();
  }
}

// The threads waiting for `dotfiles-apply` to install a dotfiles change (`~/.local/state/dotfiles-apply/waiters/*.json`).
function readInstallWaiters(): Set<string> {
  const dir = path.join(path.dirname(LOG_PATH), "../dotfiles-apply/waiters");
  const threads = new Set<string>();
  try {
    if (!fs.existsSync(dir)) return threads;
    for (const name of fs.readdirSync(dir)) {
      if (!name.endsWith(".json")) continue;
      try {
        const row = JSON.parse(fs.readFileSync(path.join(dir, name), "utf8"));
        if (row && typeof row === "object" && typeof row.thread === "string" && row.thread) threads.add(row.thread);
      } catch {}
    }
  } catch {}
  return threads;
}

// Retries install wakes when `waiters/` is non-empty.
async function deliverInstallWakes(): Promise<boolean> {
  const bin = process.env.WATCHDOG_DOTFILES_APPLY_BIN || path.join(os.homedir(), ".local/bin/dotfiles-apply");
  if (!fs.existsSync(bin)) return false;
  const stateHome = path.resolve(path.dirname(LOG_PATH), "..");
  const r = await runCommandResult(bin, ["--deliver-wakes"], { timeout: 30_000, env: { ...process.env, PATH: checkPath(), XDG_STATE_HOME: stateHome } });
  if (r.code !== 0) {
    appendWorkflowLog("watchdog-hourly", "unavailable", (r.stderr || r.stdout || `exit ${r.code}`).trim().slice(0, 240), { action: "watchdog-install-wake" });
    return false;
  }
  return true;
}

// Read-only against the database; it changes only `alerted` and `found`, and nothing when the query fails.
interface Handoff { key: string; created_at: string; updated_at: string; request: boolean; handoff: string; lead?: string; card?: string; words?: string }
interface DecisionRef { item?: string; runId?: string }
export interface DecisionRow extends DecisionRef { kind: string; folded_cards?: DecisionRef[] }

export function unclaimedRequests(board: Handoff[], leads: Pick<LeadRow, "title" | "thread_id">[], cards: DecisionRow[], now: number, reasons: Record<string, string> = {}): string[] {
  const threads = new Set(leads.map(row => row.thread_id));
  const titles = new Map<string, string>();
  for (const lead of leads) {
    for (const [group] of lead.title.matchAll(/\bAGENT-\d+\b(?:,\s*\d+\b)*/gi)) {
      for (const [id] of group.matchAll(/\d+/g)) titles.set("AGENT-" + id, lead.thread_id);
    }
  }
  const decisions = cards.flatMap(row => row.kind === "card" ? [row] : row.folded_cards ?? []);
  const waiting = new Map(decisions.map(d => [d.item?.match(/\bAGENT-\d+\b/i)?.[0].toUpperCase(), d]));
  const open = new Map(board.map(row => [row.key, row]));
  const covered = (start: Handoff) => {
    const seen = new Set<string>();
    let row: Handoff | undefined = start;
    while (row && !seen.has(row.key)) {
      const { key, handoff, card } = row;
      seen.add(key);
      const via = row === start ? "" : start.handoff;
      if (row.lead && threads.has(row.lead)) return via || "Given to: " + row.lead;
      if (titles.has(key)) return via || "lead title: " + titles.get(key);
      const decision = waiting.get(key) ?? (card && decisions.find(d => d.runId?.startsWith(card)));
      if (decision) return via || "open card: " + (decision.runId ?? key);
      const given = /^Given to: (\S+)/.exec(handoff);
      if (given) return threads.has(given[1].replace(/\.$/, ""));
      const end = /^Waits for: \S.*, until (.+)$/.exec(handoff)?.[1];
      if (!end) return false;
      if (end.startsWith("card ")) return decisions.some(d => d.runId === end.slice(5));
      if (/^\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d(?:\.\d+)?)?Z)?$/.test(end)) return Date.parse(end) > now;
      row = open.get(end);
    }
    return false;
  };
  return board.filter(row => {
    if (!row.request) return false;
    const reason = covered(row);
    if (!reason) return true;
    reasons[row.key] = typeof reason === "string" ? reason : row.handoff;
    return false;
  }).sort((a, b) => a.created_at.localeCompare(b.created_at)).map(row => row.key);
}

const REQUEST_NOTICE = "Check for a lead or a named wait, oldest first: ";
async function readBoard(alerted: Alerted) {
  if (stewardHostname() !== "omarchy" || watchdogCheckOff("STEWARD_WATCHDOG_REQUESTS")) return;
  const started = Date.now();
  const result = await runCommandResult(planeItemBin(process.env.WATCHDOG_PLANE_ITEM_BIN), ["list", "AGENT", "--handoffs"],
    { input: JSON.stringify(alerted.handoffs ?? {}), timeout: WATCHDOG_PERIOD_MS });
  if (result.timedOut || result.code !== 0) throw Error(result.timedOut ? "plane-item timed out" : `plane-item exited ${result.code}`);
  let board: Handoff[];
  try {
    board = JSON.parse(result.stdout);
    if (!board.every(row => typeof row.request === "boolean" && typeof row.handoff === "string" && (row.lead == null || typeof row.lead === "string"))) throw Error();
  } catch {
    throw Error("plane-item returned invalid handoffs");
  }
  return { board, started };
}

function scanRequests(now: number, leads: LeadRow[], alerted: Alerted, found: Candidates, board: Handoff[], started: number, cards?: DecisionRow[]) {
  if (!cards) throw Error("open-items returned no decision list");
  const covered: Record<string, string> = {};
  const gaps = unclaimedRequests(board, leads, cards, now, covered);
  const changed = board.filter(row => alerted.handoffs?.[row.key]?.updated_at !== row.updated_at).length;
  alerted.handoffs = Object.fromEntries(board.map(row => [row.key, row]));
  // A second request can arrive while the first is still unclaimed. Ignore metadata edits.
  const fresh = raiseFaults(alerted.requests, new Map(gaps.map(key => [key + ":" + (alerted.handoffs?.[key].words ?? ""), key])));
  // A failed send can be joined by an older loss. Rebuild just this line, in current board order.
  const pending = new Set(fresh);
  alerted.untold.stuck = alerted.untold.stuck.filter(line => {
    if (!line.startsWith(REQUEST_NOTICE)) return true;
    for (const key of line.match(/AGENT-\d+/g) ?? []) pending.add(key);
    return false;
  });
  const due = gaps.filter(key => pending.has(key));
  if (due.length) noteStuck(found, REQUEST_NOTICE + due.join(", ") +
    ". Record “Given to: THREAD” or “Waits for: count: WHAT, until YYYY-MM-DD”. Use delivery or renewal for those waits. For another active job or an answer use “Waits for: REASON, until ACTIVE_ITEM” or “Waits for: answer, until card FULL_RUN_ID”. For unrelated work use plane-item comment ITEM --text 'Request: none'.");
  found.requestAlerts = due.length;
  appendWorkflowLog("watchdog-hourly", "ok", "", { action: "watchdog-requests", changed, gaps, fresh, covered, duration_ms: Date.now() - started });
}

async function scanLeads(now: number, dbPath: string, sqliteBin: string, alerted: Alerted, found: Candidates, held: Set<string>, installWaiters: Set<string>, listed: Set<string>, assigned?: Set<string>): Promise<LeadRow[]> {
  const excluded = nonLeadThreads();
  const candidates = (await sqliteRows(sqliteBin, dbPath, LEADS_SQL(new Date(now).toISOString(), new Date(now - LEAD_WAIT_MS).toISOString(), assigned ?? new Set()))) as unknown as LeadRow[];
  const rows = candidates.filter(r => !excluded.has(bareId(r.thread_id)));
  const working = rows.some((r) => !r.excused) ? await threadsWithJobs() : new Set();
  const live = (r: LeadRow) => r.excused || working.has(r.thread_id) || installWaiters.has(r.thread_id);
  const due = dueLeads(rows.map(r => {
    const id = r.thread_id;
    const guarded = listed.has(id);
    const mark = alerted.leads[id];
    if (!guarded && mark?.checkHold) delete alerted.leads[id];
    const excused = r.pinned || r.child || held.has(id) || (!r.repeat && live(r));
    if (guarded && !excused && now - Date.parse(r.ended) >= LEAD_WAIT_MS &&
        !(mark?.checkHold && mark.stop === r.stop)) {
      noteStuck(found, `Check whether the hold for lead ${id} still applies. Leave it stopped until the person who held it releases it.`);
      alerted.leads[id] = { stop: r.stop, remindedAt: now, told: true, checkHold: true };
    }
    return { ...r, excused: guarded || excused ? 1 : 0 };
  }), alerted.leads, now, assigned !== undefined);
  found.leadsToRemind = due.remind;
  for (const stop of due.tell) {
    alerted.leads[stop.threadId].told = true;
    noteStuck(found, leadLine(stop, rows.find((r) => r.thread_id === stop.threadId)?.title));
  }
  return rows.flatMap(r => {
    if (!r.child && live(r)) return [r];
    return (r.child || !r.pinned) && assigned?.has(r.thread_id) ? [{ ...r, title: "" }] : [];
  });
}

const CIRCLES_RULE = "Rule: one last recheck, then cut or stop.";

async function openReviewLeads(dbPath: string, sqliteBin: string, runIds: string[]): Promise<Map<string, string>> {
  const leads = new Map<string, string>();
  const unique = [...new Set(runIds.filter(Boolean))];
  if (!unique.length || !findOnPath(sqliteBin) || !fs.existsSync(dbPath)) return leads;
  const excluded = nonLeadThreads();
  const inList = unique.map(sqlQuote).join(",");
  const sql = `SELECT w.run_id, json_extract(w.input_json,'$.notifyThreadId') AS lead_id,
    CASE WHEN EXISTS (
      SELECT 1 FROM orchestration_v2_projection_threads t
      WHERE t.thread_id IN (
        json_extract(w.input_json,'$.notifyThreadId'),
        'mcp:' || json_extract(w.input_json,'$.notifyThreadId'),
        CASE WHEN json_extract(w.input_json,'$.notifyThreadId') LIKE 'mcp:%'
             THEN substr(json_extract(w.input_json,'$.notifyThreadId'), 5)
             ELSE json_extract(w.input_json,'$.notifyThreadId') END
      )
      AND t.archived_at IS NULL AND t.deleted_at IS NULL
      AND (NOT json_valid(t.payload_json) OR json_extract(t.payload_json,'$.settledAt') IS NULL)
    ) THEN 1 ELSE 0 END AS is_open
  FROM workflow_runs w
  WHERE w.workflow = 'review' AND w.run_id IN (${inList});`;
  try {
    for (const row of await sqliteRows(sqliteBin, dbPath, sql)) {
      const runId = typeof row.run_id === "string" ? row.run_id : "";
      const leadId = typeof row.lead_id === "string" ? row.lead_id.trim() : "";
      if (!runId || !leadId || !THREAD_ID_RE.test(leadId) || Number(row.is_open) !== 1) continue;
      const bare = bareId(leadId);
      if (!bare || excluded.has(bare)) continue;
      leads.set(runId, leadId);
    }
  } catch {
  }
  return leads;
}

async function isOpenThread(dbPath: string, sqliteBin: string, threadId: string): Promise<boolean> {
  const bare = bareId(threadId);
  if (!bare || !findOnPath(sqliteBin) || !fs.existsSync(dbPath)) return false;
  const sql = `SELECT 1 AS ok FROM orchestration_v2_projection_threads
    WHERE thread_id IN (${sqlQuote(bare)}, ${sqlQuote(`mcp:${bare}`)})
      AND archived_at IS NULL AND deleted_at IS NULL
      AND (NOT json_valid(payload_json) OR json_extract(payload_json,'$.settledAt') IS NULL)
    LIMIT 1;`;
  try {
    return (await sqliteRows(sqliteBin, dbPath, sql)).length > 0;
  } catch {
    return false;
  }
}

function clearUntoldLine(saved: Alerted, line: string): void {
  saved.untold.stuck = saved.untold.stuck.filter((item) => item !== line);
  if (saved.untold.main.length + saved.untold.stuck.length === 0) saved.untold.marker = "";
}

async function tellCirclesLeads(alerts: readonly CircleAlert[]): Promise<number> {
  const p = commonPaths();
  let sent = 0;
  for (const { threadId, line, at } of alerts) {
    const told = (saved: Alerted) => clearUntoldLine(saved, line);
    if (await isOpenThread(p.t3Db, p.sqliteBin, threadId)) {
      const { ok } = await deliverNotice("review-circles", threadId, `Watchdog: ${line}\n${CIRCLES_RULE}`, { items: [line], told, job: jobAt(threadId, at) });
      if (ok) {
        sent += 1;
        continue;
      }
    }
    await deliverNotice("stuck-work", readThreadId().threadId, faultNotice([], [line]), { items: [line], told, job: jobAt(threadId, at) });
  }
  return sent;
}

const LEAD_REMINDER = "Watchdog: you stopped with an open chat, and nothing will wake you: no pending checks, open card, running helper, timer, install alarm or running job. If you wait for something, look whether it is already done and set an alarm for it if not (`watch_pull_request`, `dotfiles-apply --wake-when-installed`, or a one-off `schedule_task`); if you owe nothing, settle this thread.";

// One reminder for each. The marker is the same for the same stop, so one that T3 took without saying so is found in T3's record at the next scan, and is not sent twice.
async function remindLeads(now: number, leads: readonly LeadStop[], paths: ReturnType<typeof watchdogPaths>): Promise<number> {
  let sent = 0;
  for (const { threadId, stop, minutes, repeat } of leads) {
    const sql = LEADS_SQL(new Date(now).toISOString(), new Date(now - LEAD_WAIT_MS).toISOString(), new Set([threadId]), threadId);
    const [current] = await sqliteRows(paths.sqliteBin, paths.t3Db, sql);
    if (!current || current.stop !== stop || current.pinned || current.child ||
        (repeat ? !repeat.split(",").every(pair => String(current.repeat).split(",").includes(pair)) : current.excused)) continue;
    const state = fs.existsSync(paths.stateFile) ? fs.readFileSync(paths.stateFile, "utf8") : "";
    const holds = holdSnapshot(state, now, readAlerted(paths.alertedPath).holdAnchor);
    if (holds.heldLeads.has(threadId) || holds.threads.has(threadId)) continue;
    const pairs = repeat?.split(",").map(pair => pair.split(":")) ?? [];
    const completion = Math.max(0, ...pairs.map(pair => Number(pair[1])));
    const marker = LEAD_MARKER + (completion ? "check-" + completion : Date.parse(stop).toString(36));
    const message = repeat ? `Watchdog: repeated checks finished on ${pairs.map(([number]) => "#" + number).join(", ")}. Check the result. Keep any pause or hold in effect.` : LEAD_REMINDER;
    const { ok } = await deliverNotice("no-alarm", threadId, message, { marker, job: jobAt(threadId, stop), told: (saved) => { saved.leads[threadId] = { stop, remindedAt: now, told: false, completion: completion || saved.leads[threadId]?.completion }; } });
    if (!ok) continue; // its `watchdog-delivery` row says why, and the next scan tries again
    sent += 1;
    appendWorkflowLog("watchdog-hourly", "reminded", "", { action: "watchdog-lead", threadId, minutes, repeat });
  }
  return sent;
}

const stripT3Prefix = (v: unknown): string => (typeof v === "string" ? v.trim().replace(/^t3:/, "") : "");

// L4 cap: an agent hold ends at most this long after its anchor (Trust 2.2a).
const HOLD_CAP_MS = 24 * 3_600_000;
// A park starts when its reference appears in a parked list or section.
// Moving the reference elsewhere ends the episode, even if its owner record remains on disk.
export function holdSnapshot(state: string | undefined, now: number, prior: Record<string, string>, ownerHolds: Record<string, unknown>[] = []) {
  const threads = new Set<string>();
  const anchors: Record<string, string> = {};
  const heldLeads = new Set<string>();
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
      if (THREAD_ID_RE.test(id) && /^held$/i.test(heading[0])) heldLeads.add(id);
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
  return { threads, anchors, heldLeads };
}

// One path for every watchdog notice (Trust 2.2a): sent whole with a unique marker, and each send is logged.
const newMarker = (kind: string): string => `wd-${kind}-${watchdogNow().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;

// `ok` only when T3 confirmed the send or T3's own record shows the message (deliverToThread). `extra.items` names the things the notice is about, for the log row.
// `extra.marker` is the marker of an earlier try at the same text. `extra.told` changes the state file once the notice was delivered.
async function deliverNotice(kind: string, dest: string, text: string, extra: { items?: string[]; marker?: string; job?: string; told?: (saved: Alerted) => void } = {}): Promise<{ ok: boolean; detail: string; route: "relay" | "direct" }> {
  const marker = extra.marker || newMarker(kind);
  const route = isRelayTarget(dest) ? "relay" : "direct";
  const { state, detail, recovery } = dest === "" ? { state: "absent", detail: "no Coordinator thread id; the notice was not sent", recovery: undefined } : await deliverToThread(runIntentCommand, dest, `${text}\n\n[${marker}]`, false, extra.job, true);
  const ok = state === "delivered";
  if ((ok || recovery) && extra.told) updateAlerted(extra.told);
  // `state` tells a send that failed ("absent") from one that may still arrive ("unknown").
  appendWorkflowLog("watchdog-hourly", ok ? "sent" : "not-sent", `${kind} ${detail}`.trim().slice(0, 240), { action: "watchdog-delivery", kind, marker, route, state, recovery, destination: dest, items: extra.items ?? [], notifyFailures: ok ? 0 : 1 });
  return { ok, detail, route };
}

type MainCheck = (now: number, state: Record<string, string>) => Promise<string[]>;
type MergeGapCheck = (now: number, told?: string) => Promise<MergeGap | undefined>;
async function scanCandidates(now: number, p: ReturnType<typeof watchdogPaths>, mainCheck: MainCheck, mergeGapCheck?: MergeGapCheck, cards?: DecisionRow[]): Promise<Candidates> {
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
  found.mergeGap = await mergeGapCheck?.(now, alerted.main.mergeGapTold);

  const readErrors = new Map<string, string>();
  let state: string | undefined = "";
  try {
    state = fs.readFileSync(p.stateFile, "utf8");
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "ENOENT") {
      state = undefined;
      readErrors.set("state-md", "coordinator: cannot read STATE.md");
    }
  }
  // Owner-hold records survive log rotation and deletion of the watchdog's deduplication cache.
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
      const r = await scanJsonl(logRows(p.agentCheckLog, /"error(?:-let-through)?"/), now - AGENT_CHECK_WINDOW_MS, (row) => row.outcome === "error" || row.outcome === "error-let-through", (row) => `agent-check ${row.action ?? "?"} ${row.rule ?? ""} ${row.outcome}`.replace(/\s+/g, " ").trim());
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
      await scanWorkflowFailures(logRows(LOG_PATH, /"outcome"/), cutoff, alerted, found);
    }
  } catch (err) {
    crash("cannot read workflows.jsonl", err);
  }

  try {
    const log = path.join(path.dirname(LOG_PATH), "../coordinator/actions.jsonl");
    const circlesRetainCutoff = now - 7 * DAY_MS;
    for (const [prKey, saved] of Object.entries(alerted.circles)) {
      if (!(Number(saved) >= circlesRetainCutoff)) delete alerted.circles[prKey];
    }
    const latest = new Map<string, { outcome: string; at: number; line: string; run: string; cleared: boolean }>();
    for (const row of fs.existsSync(log) ? readJsonlRows(log, ACTION_LOG_TAIL_BYTES) : []) {
      const at = Date.parse(String(row.ts));
      if (row.action !== "review" || row.stage !== "circles" || !(at >= circlesRetainCutoff)) continue;
      if (row.outcome !== "churn" && row.outcome !== "progress") continue;
      const prKey = `${row.repo}#${row.pr}`;
      const prev = latest.get(prKey);
      const alertedAt = Number(alerted.circles[prKey]);
      if (row.outcome === "progress") {
        if (Number.isFinite(alertedAt) && at <= alertedAt) continue;
        const cleared = (prev?.cleared ?? false) || Number.isFinite(alertedAt);
        latest.set(prKey, { outcome: "progress", at, line: "", run: "", cleared });
      } else if (at >= cutoff) {
        const cleared = prev?.cleared ?? false;
        const sourceTag = row.source === "links" || row.source === "model" ? ` (${row.source})` : "";
        const run = typeof row.run === "string" ? row.run : "";
        latest.set(prKey, { outcome: "churn", at, line: `going in circles${sourceTag}: ${prKey}, review round ${row.round}: ${row.reason}`, run, cleared });
      }
    }
    const freshChurn: Array<{ prKey: string; run: string; line: string; at: number }> = [];
    for (const [prKey, state] of latest) {
      if (state.outcome === "progress") {
        delete alerted.circles[prKey];
      } else if (alerted.circles[prKey] === undefined || state.cleared) {
        alerted.circles[prKey] = String(state.at);
        found.churnAlerts += 1;
        freshChurn.push({ prKey, run: state.run, line: state.line, at: state.at });
      } else {
        alerted.circles[prKey] = String(Math.max(Number(alerted.circles[prKey]) || 0, state.at));
      }
    }
    if (freshChurn.length > 0) {
      const leadsByRun = await openReviewLeads(p.t3Db, p.sqliteBin, freshChurn.map(c => c.run));
      for (const { prKey, run, line, at } of freshChurn) {
        const lead = run ? leadsByRun.get(run) : undefined;
        if (lead) {
          found.circlesToTell.push({ threadId: lead, line, at });
          found.details.push(line);
        } else {
          noteStuck(found, line);
        }
      }
    }
  } catch (err) {
    crash("cannot read actions.jsonl", err);
  }

  // 3. live T3 workflow runs: a failed run is stuck and counted here. A paused run is an open item (processOpenItems), not counted here. If the list itself cannot be had, that is a crash.
  let starts: Map<string, number> | undefined;
  try {
    const runs = await readWorkflowRuns(p);
    starts = newestStarts(runs);
    newStuckRuns(stuckRuns(runs), alerted, found);
  } catch (err) {
    crash("`t3 workflow list` failed", err);
  }

  // 4. the T3 server's own trace (and its rotated files), when there is one
  try {
    for (const file of traceFilesInWindow(p.tracePath, cutoff)) {
      for await (const row of logRows(file, /"Failure"/)) {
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

  try {
    scanMistakesPage(p.mistakesRuns, now, alerted, found);
  } catch (err) {
    crash("cannot read the record of the page of repeated failures", err);
  }

  // 6. T3 links close to their expiry, read straight from `t3 environment list`
  try {
    await scanLinkExpiry(p, now, alerted, found);
  } catch (err) {
    crash("`t3 environment list` failed", err);
  }

  // 7. scheduled workflows that stopped waking
  try {
    await scanMissedWakes(now, alerted, found, starts);
  } catch (err) {
    crash("cannot check the scheduled wakes", err);
  }

  // 8. stalled threads and orphaned subagents in T3's own database (read-only)
  const paceHeld = await readPaceHeld();
  const allHeld = paceHeld.size > 0 ? new Set([...holds.threads, ...paceHeld]) : holds.threads;
  if (watchdogCheckOff("STEWARD_WATCHDOG_THREADS")) found.threadsInfo = "off";
  else found.threadsInfo = await scanThreads(p.t3Db, p.sqliteBin, alerted, found, allHeld).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 9. the Kubernetes Discord stewards listed in agents.json
  if (watchdogCheckOff("STEWARD_WATCHDOG_K8S")) found.stewardsInfo = "off";
  else found.stewardsInfo = await scanStewards(p.opBin, p.kubectlBin, p.agentsRegister, alerted, found, now).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 10. leads that stopped without an alarm. A database that the thread check could not read is reported there.
  const installWaiters = readInstallWaiters();
  if (installWaiters.size > 0) found.hasInstallWaiters = true;
  if (found.threadCheckStreak === 0) {
    const boardError = (err: unknown) => {
      crash("cannot check open requests", err);
      appendWorkflowLog("watchdog-hourly", "unavailable", found.details.at(-1) ?? "", { action: "watchdog-requests" });
    };
    const snapshot = await readBoard(alerted).catch(err => {
      boardError(err);
      return null;
    });
    const assigned = snapshot === null ? undefined : new Set(snapshot?.board.flatMap(row => row.lead ? [row.lead] : []) ?? []);
    try {
      const leads = await scanLeads(now, p.t3Db, p.sqliteBin, alerted, found, allHeld, installWaiters, holds.heldLeads, assigned);
      if (snapshot) {
        try {
          scanRequests(now, leads, alerted, found, snapshot.board, snapshot.started, cards);
        } catch (err) {
          boardError(err);
        }
      }
    } catch (err) {
      crash("cannot read which leads have an alarm", err);
    }
  }

  // 11. AGENT-506: count how often agents hit their memory limit (app-t3code.slice memory.events `high`) since the last scan; alert Coordinator after 3 scans in a row > 1,000.
  scanMemoryLimit(alerted, found);
  scanMemoryCeiling(alerted, found);

  takeUntold(alerted, found, allHeld);
  // Every check has run by now, so one that is not in `broken` works. A broken one stays a candidate on every scan and is told once.
  found.stuck.push(...raiseFaults(alerted.crashes, broken).map((line) => `a watchdog check does not work: ${line}`));

  pruneRows(alerted, cutoff);
  const problem = saveScan(p.alertedPath, alerted, alertedBefore, found);
  if (problem) found.details.push(`could not save ${path.basename(p.alertedPath)} (alerts may repeat): ${problem}`);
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
  const problem = writeAlerted(proof.alertedPath, alerted);
  if (problem) found.details.push(`could not save the proof alerted file: ${problem}`);
  return found;
}

const MEMORY_LIMIT_THRESHOLD = 1000;
const MEMORY_LIMIT_STREAK = 3;

function memoryEventsPath(): string {
  if (process.env.WATCHDOG_MEMORY_EVENTS_PATH !== undefined) return process.env.WATCHDOG_MEMORY_EVENTS_PATH;
  if (stewardHostname() !== "omarchy" || process.platform !== "linux" || typeof process.getuid !== "function") return "";
  const uid = process.getuid();
  return `/sys/fs/cgroup/user.slice/user-${uid}.slice/user@${uid}.service/app.slice/app-t3code.slice/memory.events`;
}

// Reads `high <N>` from app-t3code.slice's cgroup memory.events (AGENT-506). Logs the delta on every scan and notifies Coordinator (never Main) once when 3 consecutive scans exceed 1,000.
function scanMemoryLimit(alerted: Alerted, found: Candidates): void {
  const eventsFile = memoryEventsPath();
  if (!eventsFile) return;
  let text = "";
  try {
    text = fs.readFileSync(eventsFile, "utf8");
  } catch {
    if (alerted.memoryLimit) alerted.memoryLimit = { ...alerted.memoryLimit, lastHigh: null, streak: 0 };
    return;
  }
  const match = /^high\s+(\d+)\s*$/m.exec(text);
  if (!match) {
    if (alerted.memoryLimit) alerted.memoryLimit = { ...alerted.memoryLimit, lastHigh: null, streak: 0 };
    return;
  }
  const currentHigh = Number(match[1]);
  if (!Number.isFinite(currentHigh) || currentHigh < 0) {
    if (alerted.memoryLimit) alerted.memoryLimit = { ...alerted.memoryLimit, lastHigh: null, streak: 0 };
    return;
  }
  const prev = alerted.memoryLimit ?? { lastHigh: null, streak: 0 };
  const delta = prev.lastHigh === null || currentHigh < prev.lastHigh ? 0 : currentHigh - prev.lastHigh;
  const streak = delta > MEMORY_LIMIT_THRESHOLD ? prev.streak + 1 : 0;
  found.memoryLimitHits = delta;
  found.memoryLimitStreak = streak;
  if (streak === MEMORY_LIMIT_STREAK) {
    found.memoryLimitAlerts += 1;
    noteStuck(found, `agents hit their memory limit (app-t3code.slice) above ${MEMORY_LIMIT_THRESHOLD.toLocaleString("en-US")} times for ${streak} scans in a row (since the previous scan: ${delta.toLocaleString("en-US")})`);
  }
  alerted.memoryLimit = { ...alerted.memoryLimit, lastHigh: currentHigh, streak };
}

// The ceiling of the agents' group (app-t3code.slice.d/40-agent-fence.conf): says how many of its processes the kernel ended since the last scan (`oom_kill`), and says once when the kernel
// option is gone that lets a memory guarantee reach the programs under a group. The homelab play 83_omarchy_memory_guarantee.yaml sets that option and the guarantees; Calico mounts the same file
// system again when it starts, and that takes the option off. Nothing is said while no guarantee is set.
function scanMemoryCeiling(alerted: Alerted, found: Candidates): void {
  const eventsFile = memoryEventsPath();
  if (!eventsFile) return;
  const read = (file: string): string => { try { return fs.readFileSync(file, "utf8"); } catch { return ""; } };
  const state: MemoryLimitState = alerted.memoryLimit ?? { lastHigh: null, streak: 0 };
  const match = /^oom_kill\s+(\d+)\s*$/m.exec(read(eventsFile));
  const ended = match ? Number(match[1]) : null;
  const before = state.lastEnded ?? null;
  // After a restart of the computer the group is a new one, and every death it counts is new. A lower count means the same.
  const boot = read(process.env.WATCHDOG_BOOT_ID_PATH ?? "/proc/sys/kernel/random/boot_id").trim();
  const fresh = state.boot !== undefined && boot !== "" && state.boot !== boot;
  const more = ended === null || before === null ? 0 : fresh || ended < before ? ended : ended - before;
  if (more > 0) {
    found.memoryEnded = more;
    found.memoryLimitAlerts += 1;
    noteStuck(found, `memory ran out for the agents: Linux ended ${more} of their processes since the previous scan. A job says so in its own end message. Which ones: journalctl -k -g "Memory cgroup out of memory"`);
  }
  const root = process.env.WATCHDOG_CGROUP_ROOT ?? "/sys/fs/cgroup";
  const guaranteed = Number(read(path.join(root, "user.slice/memory.low")).trim()) > 0;
  const mount = read(process.env.WATCHDOG_MOUNTINFO_PATH ?? "/proc/self/mountinfo").split("\n").find((line) => line.split(" ")[4] === "/sys/fs/cgroup") ?? "";
  const guaranteeOff = guaranteed && mount !== "" && !mount.includes("memory_recursiveprot");
  if (guaranteeOff && !state.guaranteeOff) {
    found.memoryLimitAlerts += 1;
    noteStuck(found, "the memory guarantee for the cluster and T3 on omarchy does nothing now: the kernel option memory_recursiveprot is gone. Put it back: run the homelab play 83_omarchy_memory_guarantee.yaml again");
  }
  alerted.memoryLimit = { ...state, lastEnded: ended ?? before, boot: ended === null ? state.boot : boot, guaranteeOff };
}

// How many faults a scan found. Diagnostics and faults told before never enter it.
function candidateCountOf(c: Candidates): number {
  return c.main.length + (c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0) + c.sourceErrors + c.workflowFailures + c.crashedRuns + c.traceErrors + c.planeSyncFailures + c.planeSyncStale
    + c.linksExpiring + c.missedWakes + c.mistakesPageStale + c.churnAlerts + c.incompleteApprovals + c.stalledThreads + c.threadCheckFailures + c.orphanSubagents + c.stewardFaults + c.memoryLimitAlerts + (c.carriedOver ?? 0) + (c.requestAlerts ?? 0);
}

// ---- Watchdog allowances, slot-open wake, and pace-check tick (consolidated into watchdog-hourly) ----
const ALLOWANCE_HOUR_MS = 3_600_000;
const ALLOWANCE_CHECK_TIMEOUT_MS = 120_000;
const SLOT_WAKE_LOOKBACK_MS = 12 * 60_000;

// `test` sends one message marked as a test, whatever the numbers. It remembers nothing, so it hides no real warning.
async function warnAllowances(now: number, test = false): Promise<string> {
  const script = stewardCheckPath("allowance-check.ts");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(script)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "allowances", ...(test ? { test } : {}), ...extra });
    return outcome;
  };
  try {
    const state = readAllowanceState();
    if (!test) saveAllowanceState({ ...state, checkedAt: now });
    if (watchdogCheckOff("STEWARD_WATCHDOG_ALLOWANCES")) return row("off", "STEWARD_WATCHDOG_ALLOWANCES=0");
    const run = await runStewardCheck(script, ["--t3", watchdogPaths("").t3Bin], { timeout: ALLOWANCE_CHECK_TIMEOUT_MS, input: JSON.stringify({ now, marks: state.marks, test, balance: !test }) });
    if (run.code !== 0) return row("unavailable", run.timedOut ? "the check timed out" : `the check exited ${run.code}: ${lastLineOf(run.stderr)}`);
    const { notices, marks, ...reading } = JSON.parse(lastLineOf(run.stdout));
    if (!test) saveAllowanceState({ checkedAt: now, marks });
    const coord = readThreadId().threadId;
    const resolveRole = (role: string): string => (role === "main" ? MAIN_THREAD_ID : role === "coordinator" ? coord : role);
    const allRoles = test ? ["main"] : coord === MAIN_THREAD_ID ? ["main"] : ["main", "coordinator"];
    let unsent = 0;
    for (const notice of notices) {
      const roles: string[] = test ? ["main"] : (Array.isArray(notice.targets) && notice.targets.length ? [...new Set(notice.targets)] : allRoles);
      const remaining = new Set<string>(roles);
      const markFor = () => (remaining.size === 0 ? notice.mark : { ...notice.mark, pending: [...remaining], pendingText: notice.text, pendingName: notice.name });
      for (const role of roles) {
        const dest = resolveRole(role);
        const isBackIn = notice.mark?.side === "in" && (role === "coordinator" || role === "main") &&
            reading.paceChanges?.some((c: { name: string; to: string; reset?: boolean }) =>
              c.name === notice.name && c.to === "in" && !c.reset);
        const isTooSlow = notice.mark?.side === "too slow" && role === "coordinator";
        if (!test && (isBackIn || isTooSlow) &&
            collectNotices() && await collectUpdate(runCommandResult, role, notice.text)) {
          remaining.delete(role);
          const latest = readAllowanceState();
          saveAllowanceState({ ...latest, marks: { ...latest.marks, [notice.key]: markFor() } });
          continue;
        }
        const sent = await deliverNotice("allowance", dest, notice.text, {
          items: [notice.name],
          // Save progress as each role receives the notice; any missed role stays in `mark.pending` for the next scan.
          told: (saved) => {
            if (test || !saved.allowances) return;
            remaining.delete(role);
            saved.allowances.marks[notice.key] = markFor();
          },
        });
        if (!sent.ok) unsent += 1;
      }
      if (!test && remaining.size > 0) {
        const latest = readAllowanceState();
        saveAllowanceState({ ...latest, marks: { ...latest.marks, [notice.key]: markFor() } });
      }
    }
    const outcome = unsent > 0 ? "not-sent" : notices.length > 0 ? "warned" : reading.allowances.some((a: { state: string }) => a.state !== "not known") ? "ok" : "unavailable";
    return row(outcome, "", { ...reading, checkedAt: new Date(now).toISOString(), warnings: notices.map((n: { text: string }) => n.text) });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

const NEWEST_SETTLED_SQL = `SELECT json_extract(t.payload_json, '$.settledAt') AS settled_at
FROM orchestration_v2_projection_threads t
WHERE t.deleted_at IS NULL AND t.archived_at IS NULL AND json_valid(t.payload_json)
  AND json_extract(t.payload_json, '$.createdBy') = 'agent'
  AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
  AND json_extract(t.payload_json, '$.settledAt') IS NOT NULL
  AND (SELECT json_extract(m.payload_json, '$.text') FROM orchestration_v2_projection_messages m WHERE m.thread_id = t.thread_id AND m.role = 'user' ORDER BY m.created_at LIMIT 1) LIKE 'Seat: Lead%'
ORDER BY julianday(json_extract(t.payload_json, '$.settledAt')) DESC LIMIT 1;`;

// Ten-minute slot-open wake (AGENT-647): detects a settled lead thread (`Seat: Lead%`) or a model's weekly headroom flipping non-positive -> positive on an hourly look (using `lead-next --json`'s own `models` list; zero room math here).
async function wakeOnSlotOpen(now: number): Promise<string> {
  const bin = process.env.WATCHDOG_LEAD_NEXT_BIN || path.join(os.homedir(), ".local/share/blood/bin/lead-next");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "slot-open", ...(settleQueryErr ? { settle_query_error: settleQueryErr } : {}), ...extra });
    return outcome;
  };
  let settleQueryErr = "";
  try {
    if (watchdogCheckOff("STEWARD_WATCHDOG_SLOT_WAKE")) return row("off", "STEWARD_WATCHDOG_SLOT_WAKE=0");
    const state = readSlotWakeState();
    const { t3Db, sqliteBin } = watchdogPaths("");
    let newestSettled = "";
    if (fs.existsSync(t3Db)) {
      try {
        const rows = JSON.parse((await runText(sqliteBin, ["-readonly", "-json", t3Db, NEWEST_SETTLED_SQL], { timeout: 10_000 })).trim() || "[]");
        if (Array.isArray(rows) && typeof rows[0]?.settled_at === "string" && Number.isFinite(Date.parse(rows[0].settled_at))) newestSettled = rows[0].settled_at;
      } catch (err) {
        settleQueryErr = lastLineOf(String((err as Error).message ?? err));
      }
    }
    const settledTrigger = newestSettled !== "" && Date.parse(newestSettled) > Date.parse(state.lastSettledAt || new Date(now - SLOT_WAKE_LOOKBACK_MS).toISOString());
    const allowanceAt = readAllowanceState().checkedAt;
    // The headroom is looked at once an hour, though it is read every ten minutes: near zero it can change sign with every reading.
    const scanTrigger = state.lastAllowanceAt ? allowanceAt - state.lastAllowanceAt >= ALLOWANCE_HOUR_MS : allowanceAt > now - SLOT_WAKE_LOOKBACK_MS;
    const nextSettled = newestSettled || state.lastSettledAt;
    const nextAllowanceAt = scanTrigger ? allowanceAt : state.lastAllowanceAt;
    if (!settledTrigger && !scanTrigger && !state.pendingTrigger) {
      if (nextSettled !== state.lastSettledAt || nextAllowanceAt !== state.lastAllowanceAt) saveSlotWakeState({ ...state, lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt });
      return settleQueryErr ? row("unavailable", `settled-lead query failed: ${settleQueryErr}`) : "quiet";
    }
    const started = Date.now();
    const runActionId = crypto.randomUUID();
    const res = await runCommandResult(bin, ["--json"], { timeout: 60_000, env: { ...process.env, PATH: checkPath(), LEAD_NEXT_ACTION_ID: runActionId } });
    const leadNextMs = Date.now() - started;
    if (res.code !== 0) return row("unavailable", res.timedOut ? "lead-next timed out" : `lead-next exited ${res.code}: ${lastLineOf(res.stderr)}`, { lead_next_ms: leadNextMs, lead_next_action_id: runActionId });
    const parsed = JSON.parse(res.stdout.trim()) ?? {};
    const actionId = typeof parsed.actionId === "string" && parsed.actionId ? parsed.actionId : runActionId;
    const nextRoom: Record<string, boolean> = { ...state.lastModelRoom };
    const byProvider = new Map<string, boolean>();
    if (Array.isArray(parsed.models)) {
      for (const m of parsed.models) {
        const provider = typeof m?.instanceId === "string" && m.instanceId ? (m.instanceId === "antigravity" && /^(claude|gpt)-/.test(m.model) ? m.instanceId + "/Claude and GPT" : m.instanceId) : "";
        if (!provider || typeof m?.headroomPerHour !== "number" || !Number.isFinite(m.headroomPerHour)) continue;
        byProvider.set(provider, (byProvider.get(provider) ?? false) || m.headroomPerHour > 0);
      }
    }
    const gained: string[] = [];
    for (const [provider, positive] of byProvider) {
      if (positive && state.lastModelRoom[provider] === false) gained.push(provider);
      nextRoom[provider] = positive;
    }
    gained.sort();
    const roomTrigger = gained.length > 0;
    const freshTrigger = [settledTrigger ? "lead-settled" : "", roomTrigger ? `room-returned:${gained.join(",")}` : ""].filter(Boolean).join("+");
    const resume = typeof parsed.wake === "string" ? parsed.wake : "";
    const trigger = freshTrigger || state.pendingTrigger || (resume ? "resume-ready" : "");
    if (!trigger) {
      const lastPickKey = state.lastPickKey.startsWith("resume|") ? "" : state.lastPickKey;
      saveSlotWakeState({ ...state, lastPickKey, lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom });
      return row("quiet", "scan checked, no model gained weekly room", { lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const pick = resume ? { item: { key: resume }, model: { name: parsed.wake_model || "resume" } } : parsed.pick;
    if (!pick?.item?.key || !pick?.model?.name) {
      const waitingCount = Array.isArray(parsed.waiting) ? parsed.waiting.length : 0;
      const keepPending = waitingCount > 0 || parsed.paused?.length ? trigger : "";
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: "", pendingTrigger: keepPending });
      return row("quiet", keepPending ? "edge fired, no ready pick (kept pending)" : "edge fired, no waiting items", { trigger, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const wakeCause = settledTrigger ? `settled:${nextSettled}` : roomTrigger ? `room:${nextAllowanceAt}:${gained.join(",")}` : `pending:${nextAllowanceAt}:${state.pendingTrigger}`;
    const pickKey = resume ? `resume|${resume}|${parsed.wake_id || pick.model.name}` : `${pick.item.key}|${pick.model.name}|${wakeCause}`;
    if (state.lastPickKey === pickKey) {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: pickKey, pendingTrigger: "" });
      return row("quiet", "already woke for this pick", { trigger, pick_item: pick.item.key, pick_model: pick.model.name, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const coord = readThreadId().threadId;
    const message = resume
      ? `Resume ${resume} before starting new work.${parsed.wake_model ? " Room on " + parsed.wake_model + "." : ""} ${parsed.wake_model ? "Check the latest allowance before resuming." : "Check the lead and choose the account manually."}`
      : `Slot open (${trigger}): next ready item is ${pick.item.key} (${pick.item.title}) on ${pick.model.label} (${pick.model.name}). Run \`lead-next\` to review and launch.`;
    const saveSlot = () => {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: pickKey, pendingTrigger: "" });
    };
    if (collectNotices() && await collectUpdate(runCommandResult, "coordinator", message, "slot-open")) {
      saveSlot();
      return row("told", "queued", { trigger, pick_item: pick.item.key, pick_model: pick.model.name, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const sent = await deliverNotice("slot-open", coord, message, {
      items: [pick.item.key, `lead-next:${actionId}`],
      told: (saved) => { saved.slotWake = { lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: pickKey, pendingTrigger: "" }; },
    });
    return row(sent.ok ? "told" : "not-sent", sent.ok ? "" : sent.detail, { trigger, pick_item: pick.item.key, pick_model: pick.model.name, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

// Ten-minute turn-start pace-check tick (AGENT-713): releases eligible held chats (or flushes remaining held chats while pace-check.off is present),
// delivers Coordinator notices (top-only over-pace alerts, unranked leads, room offers), and acknowledges ONLY delivered notices so failed sends retry.
async function tickPaceCheck(now: number): Promise<string> {
  const bin = process.env.WATCHDOG_PACE_CHECK_BIN || path.join(os.homedir(), ".local/share/blood/bin/pace-check");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "pace-check", ...extra });
    return outcome;
  };
  try {
    if (watchdogCheckOff("STEWARD_WATCHDOG_ALLOWANCES")) return row("off", "STEWARD_WATCHDOG_ALLOWANCES=0");
    const res = await runCommandResult(bin, ["tick", "--json"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } });
    if (res.code !== 0) return row("unavailable", res.timedOut ? "pace-check tick timed out" : `pace-check exited ${res.code}: ${lastLineOf(res.stderr)}`);
    const report = JSON.parse(lastLineOf(res.stdout)) as {
      released?: string[];
      held?: string[];
      top_only_alerts?: string[];
      room_offers?: string[];
      unranked?: { thread: string; title: string; plan: string }[];
      unranked_threads?: string[];
      top_only_plans?: string[];
      room_offer_plans?: string[];
      flush_errors?: number;
    };
    const released = Array.isArray(report.released) ? report.released : [];
    const held = Array.isArray(report.held) ? report.held : [];
    const topAlerts = Array.isArray(report.top_only_alerts) ? report.top_only_alerts : [];
    const roomOffers = Array.isArray(report.room_offers) ? report.room_offers : [];
    const unranked = Array.isArray(report.unranked) ? report.unranked : [];
    const coord = readThreadId().threadId;
    let unsent = 0;
    const ackUnranked: string[] = [];
    const ackTopPlans: string[] = [];
    const ackRoomPlans: string[] = [];

    for (let i = 0; i < topAlerts.length; i++) {
      const sent = await deliverNotice("pace-check", coord, topAlerts[i]!, { items: ["pace-check-top-only"] });
      if (sent.ok) {
        const p = report.top_only_plans?.[i];
        if (p) ackTopPlans.push(p);
      } else unsent += 1;
    }
    if (unranked.length > 0) {
      const lines = unranked.map((u) => `- ${u.thread} (${u.plan}): ${u.title} — give it a job on the board, or settle it`);
      const text = `Unranked lead(s) passed pace-check:\n${lines.join("\n")}`;
      const ok = (collectNotices() && await collectUpdate(runCommandResult, "coordinator", text))
        || (await deliverNotice("pace-check", coord, text, { items: unranked.map((u) => u.thread) })).ok;
      if (ok) {
        for (const u of unranked) ackUnranked.push(u.thread);
      } else unsent += 1;
    }
    if (roomOffers.length > 0) {
      const text = roomOffers.join("; ");
      const ok = (collectNotices() && await collectUpdate(runCommandResult, "coordinator", text))
        || (await deliverNotice("pace-check", coord, text, { items: ["pace-check-room"] })).ok;
      if (ok) {
        for (const p of report.room_offer_plans ?? []) if (p) ackRoomPlans.push(p);
      } else unsent += 1;
    }
    if (ackUnranked.length || ackTopPlans.length || ackRoomPlans.length) {
      await runCommandResult(bin, ["ack-notices"], {
        timeout: 15_000,
        input: JSON.stringify({ unranked: ackUnranked, top_only_plans: ackTopPlans, room_offer_plans: ackRoomPlans }),
        env: { ...process.env, PATH: checkPath() },
      });
    }
    const flushErrors = typeof report.flush_errors === "number" ? report.flush_errors : 0;
    const outcome = unsent > 0 || flushErrors > 0 ? "not-sent" : (topAlerts.length + unranked.length + roomOffers.length) > 0 ? "told" : released.length > 0 ? "released" : "ok";
    return row(outcome, "", { released, heldCount: held.length, topAlerts: topAlerts.length, unrankedCount: unranked.length, roomOffers: roomOffers.length, flushErrors, checkedAt: new Date(now).toISOString() });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

// ---- Paused-run notifier (S1): track paused workflow runs without an open question, record firstSeen in open-items.json, and notify owner / Coordinator ----

const OPEN_HOUR_MS = 3_600_000;
const OPEN_LADDER = { step1h: OPEN_HOUR_MS, step4h: 4 * OPEN_HOUR_MS, step12h: 12 * OPEN_HOUR_MS, repeatAfter12h: 12 * OPEN_HOUR_MS };
const OPEN_ENDED_STATUSES = ["completed", "failed", "cancelled", "stopped", "skipped"];
const OPEN_STEP_MAX = 64;
const OPEN_DETAIL_MAX = 240;
const OPEN_LOG_ACTIONS = ["open-seen", "open-told", "open-carded", "open-cleared"];
const OPEN_LOCK_STALE_MS = 120_000;
const OPEN_THREAD_GONE = /no longer available|not found/i;

export interface OpenItem {
  kind: string;
  key: string;
  runId: string | null;
  workflow: string | null;
  detail: string;
  firstSeen: string;
  lastStep: string;
  lastStepAt: string;
  toldPauseCount: number;
  owner: string;
  carded: boolean;
}

export interface OpenCommandResult {
  code: number | null;
  stdout: string;
  stderr: string;
  timedOut?: boolean;
}

type OpenShowResult = { kind: "ok"; data: any } | { kind: "not-found"; detail: string } | { kind: "error"; detail: string };

interface PausedRun {
  id: string;
  name: string;
  pauses: number;
  detail: string;
  startedAt: number; // ms, NaN when the list does not say
}

interface OpenLogInfo {
  firstSeen: string;
  lastStep: string;
  lastStepAt: string;
  carded: boolean;
  firstSightState: "untold" | "failed" | "delivered";
}

export interface OpenDeps {
  runCmd: (bin: string, args: string[], opts: { timeout: number; input?: string }) => Promise<OpenCommandResult>;
  sendToThread: (threadId: string, message: string, job?: string) => Promise<{ ok: boolean; detail: string }>;
  readThreadId: () => { threadId: string; source: string };
  appendWorkflowRow: (row: Record<string, unknown>) => void;
  logPath: string;
  openItemsPath: string;
  t3Bin: string;
  t3PausedListFile: string;
  t3QuestionsFile: string;
  pendingAsks: () => Map<string, number>;
  openDisabled: boolean;
}

export interface OpenResult {
  ok: boolean;
  detail: string;
  tracked: number;
  sent: number;
  carded: number;
  cleared: number;
}

function ladderStep(ageMs: number): string {
  if (ageMs < OPEN_LADDER.step1h) return "seen";
  if (ageMs < OPEN_LADDER.step4h) return "1h";
  if (ageMs < OPEN_LADDER.step12h) return "4h";
  if (ageMs < OPEN_LADDER.step12h + OPEN_LADDER.repeatAfter12h) return "12h";
  return `day-${Math.floor((ageMs - OPEN_LADDER.step12h) / OPEN_LADDER.repeatAfter12h)}`;
}

function stepRank(step: string): number {
  if (step === "seen") return 0;
  if (step === "1h") return 1;
  if (step === "4h") return 2;
  if (step === "12h") return 3;
  const m = /^day-([1-9][0-9]*)$/.exec(String(step));
  return m ? 3 + Number(m[1]) : -1;
}

function sanitizeStep(name: string): string {
  const s = String(name ?? "").replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, OPEN_STEP_MAX).replace(/-+$/g, "");
  return s === "" ? "paused" : s;
}

function pausedRunKey(runId: string, stepName: string): string {
  return `${runId}:${sanitizeStep(stepName)}`;
}

function stepPartOfKey(key: string): string {
  const at = key.lastIndexOf(":");
  return at < 0 ? "" : key.slice(at + 1);
}

function oneLineDetail(stepName: string, errorLine: string): string {
  const head = String(stepName ?? "").replace(/\s+/g, " ").trim();
  const err = String(errorLine ?? "").replace(/\s+/g, " ").trim();
  const text = err === "" ? head : `${head}: ${err}`;
  return text.slice(0, OPEN_DETAIL_MAX);
}

function parseJsonArray(text: string, what: string): any[] {
  const parsed = JSON.parse(String(text).trim());
  if (!Array.isArray(parsed)) throw new Error(`${what} did not return a JSON array`);
  return parsed;
}

function parsePausedRuns(text: string): PausedRun[] {
  const out: PausedRun[] = [];
  for (const r of parseJsonArray(text, "t3 workflow list --json")) {
    if (!r || typeof r !== "object" || r.status !== "paused") continue;
    const id = String(r.runId ?? r.id ?? "");
    if (id === "") continue;
    const pauses = Number.isInteger(r.pauses) && r.pauses >= 0 ? r.pauses : Number.parseInt(String(r.pauses ?? "0"), 10) || 0;
    out.push({ id, name: String(r.workflow ?? r.name ?? "?"), pauses, detail: typeof r.detail === "string" ? r.detail : "", startedAt: Date.parse(r.startedAt) });
  }
  return out;
}

function parseDecisionCards(text: string): Map<string, { runId: string; cardKey: string }> {
  const out = new Map<string, { runId: string; cardKey: string }>();
  for (const q of parseJsonArray(text, "t3 workflow questions --kind decision --json")) {
    const data = q?.request?.data ?? {};
    const cardKey = String(data.key ?? "");
    const item = typeof data.item === "string" ? data.item.trim() : "";
    if (item === "") continue;
    out.set(item, { runId: String(q.runId ?? ""), cardKey });
  }
  return out;
}

function reconstructFromLog(rows: Array<Record<string, unknown>>): Map<string, OpenLogInfo> {
  const out = new Map<string, OpenLogInfo>();
  const blank = (): OpenLogInfo => ({ firstSeen: "", lastStep: "seen", lastStepAt: "", carded: false, firstSightState: "untold" });
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    const key = typeof row.key === "string" ? row.key : "";
    if (key === "") continue;
    const action = String(row.action ?? "");
    const utc = String(row.utc ?? "");
    if (action === "open-cleared") {
      out.delete(key);
      continue;
    }
    if (!OPEN_LOG_ACTIONS.includes(action)) continue;
    const e = out.get(key) ?? blank();
    out.set(key, e);
    if (action === "open-seen") {
      if (e.firstSeen === "") e.firstSeen = utc;
    } else if (action === "open-told") {
      const reason = String(row.reason ?? "");
      if (row.delivered === true) {
        if (stepRank(String(row.step)) > stepRank(e.lastStep)) {
          e.lastStep = String(row.step);
          e.lastStepAt = utc;
        }
        if (["first-sight", "ladder", "ladder+pause-count-rose", "pause-count-rose"].includes(reason)) e.firstSightState = "delivered";
      } else if (reason === "first-sight" && e.firstSightState === "untold") {
        e.firstSightState = "failed";
      } else if (reason === "suppressed-card-open" && stepRank(String(row.step)) > stepRank(e.lastStep)) {
        e.lastStep = String(row.step);
        e.lastStepAt = utc;
      }
    } else if (action === "open-carded") {
      e.carded = true;
    }
  }
  for (const [key, e] of out) if (e.firstSeen === "") out.delete(key);
  return out;
}

function toldTally(item: { lastStep: string; toldPauseCount: number; owner: string }): { owner: number; coordinator: number } {
  const rank = stepRank(item.lastStep);
  const toOwner = (item.toldPauseCount > 0 ? 1 : 0) + Math.max(0, rank);
  const toCoordinator = Math.max(0, rank - 1);
  if (item.owner === "coordinator") return { owner: 0, coordinator: toOwner };
  return { owner: toOwner, coordinator: toCoordinator };
}

const openFirstLine = (text: string): string => String(text ?? "").trim().split("\n")[0].slice(0, 160);

function classifyShowResult(res: OpenCommandResult | null | undefined): OpenShowResult {
  if (!res) return { kind: "error", detail: "no result from t3 workflow show" };
  const stdout = String(res.stdout ?? "");
  const stderr = String(res.stderr ?? "");
  if (res.code === 0 && !res.timedOut) {
    try {
      const data = JSON.parse(stdout.trim());
      if (data && typeof data === "object" && !Array.isArray(data)) return { kind: "ok", data };
    } catch {
      // not JSON: an error below
    }
    return { kind: "error", detail: "t3 workflow show did not return a JSON object" };
  }
  if (res.code !== null && !res.timedOut && /was not found|not found/i.test(`${stderr}\n${stdout}`)) return { kind: "not-found", detail: openFirstLine(stderr || stdout) };
  if (res.timedOut) return { kind: "error", detail: "t3 workflow show timed out" };
  if (res.code === null) return { kind: "error", detail: "could not run t3" };
  return { kind: "error", detail: `t3 workflow show exit ${res.code}: ${openFirstLine(stderr)}` };
}

function isPausedItemCleared(showRes: OpenShowResult, stepPart: string): { cleared: boolean; keepUnchanged?: boolean; reason?: string; error?: string } {
  if (showRes.kind === "error") return { cleared: false, keepUnchanged: true, error: showRes.detail };
  if (showRes.kind === "not-found") return { cleared: true, reason: "run-missing" };
  const run = showRes.data.run ?? showRes.data;
  const steps = Array.isArray(showRes.data.steps) ? showRes.data.steps : [];
  if (String(run?.endedAt ?? "") !== "" || OPEN_ENDED_STATUSES.includes(String(run?.status ?? ""))) return { cleared: true, reason: "run-ended" };
  if (steps.some((s: any) => s && sanitizeStep(String(s.name ?? "")) === stepPart && s.status === "completed")) return { cleared: true, reason: "step-completed" };
  return { cleared: false, keepUnchanged: true };
}

function extractPausedStep(showData: any, listDetail: string): { stepName: string; attempts: number; errorLine: string; resolveThreadId: string } {
  const steps = Array.isArray(showData?.steps) ? showData.steps : [];
  let failed: any = undefined;
  for (const s of steps) if (s && (s.status === "failed" || s.status === "paused")) failed = s;
  const stepName = String(failed?.name ?? "") || String(listDetail ?? "") || "paused";
  const attempts = Number(failed?.attempts ?? 0) || 0;
  const errorLine = String(failed?.detail ?? "") || String(listDetail ?? "");
  const resolve = steps.find((s: any) => s && s.name === "resolve-thread");
  const resolveThreadId = String(resolve?.result?.threadId ?? "").trim();
  return { stepName, attempts, errorLine, resolveThreadId };
}

const openHours = (ms: number): string => `${Math.floor(ms / OPEN_HOUR_MS)} h ${Math.floor((ms % OPEN_HOUR_MS) / 60_000)} min`;
const openTimes = (n: number): string => (n === 1 ? "time" : "times");
const openCommandLines = (runId: string): string => `  t3 workflow resume ${runId}\n  t3 workflow cancel ${runId}`;

function firstSightMessage(item: { workflow: string | null; runId: string | null; key: string; detail: string }, attempts: number, pauses: number, pausedAgain: boolean, step: string): string {
  const runId = item.runId ?? "";
  const head = pausedAgain ? `Your paused run paused again (pause ${pauses}).` : "Your run is paused.";
  return [
    head,
    `Run: ${item.workflow ?? "?"} ${runId}`,
    `Step: ${step}`,
    `Attempts: ${attempts}`,
    `Error: ${item.detail}`,
    "Resume it, cancel it, or say in one line why neither. Do not wait for the Coordinator:",
    openCommandLines(runId),
  ].join("\n");
}

function reminderMessage(
  item: { workflow: string | null; runId: string | null; key: string; detail: string; owner: string },
  step: string,
  ageMs: number,
  tally: { owner: number; coordinator: number },
  opts: { forCoordinator: boolean; pauseRose?: { attempts: number; pauses: number; errorLine: string } },
): string {
  const runId = item.runId ?? "";
  const lines = [
    `Still open at ${step}: ${item.workflow ?? "?"} ${runId} has been paused for ${openHours(ageMs)}. Told so far (first sight and ladder steps): the owner ${tally.owner} ${openTimes(tally.owner)}, the Coordinator ${tally.coordinator} ${openTimes(tally.coordinator)}.`,
  ];
  if (opts.pauseRose) {
    lines.push(`It paused again (pause ${opts.pauseRose.pauses}, attempts ${opts.pauseRose.attempts}). Error: ${opts.pauseRose.errorLine}`);
  } else {
    lines.push(`Error: ${item.detail}`);
  }
  lines.push("What clears it: resume it, cancel it, or say why neither in one line:", openCommandLines(runId));
  if (opts.forCoordinator) {
    if (stepRank(step) >= stepRank("12h")) lines.push("You decide: resume or cancel.");
    lines.push(item.owner === "coordinator" ? "This run has no lead thread, so you are its owner." : "The owner has been told.");
    lines.push(`Item: ${item.key} (paste this key into the card if you open one by hand: "item":"${item.key}").`);
  }
  return lines.join("\n");
}

type OpenOwnerLookup = { kind: "owner"; owner: string } | { kind: "error"; detail: string };

function openOwnerOf(resolveThreadId: string, coordinatorThreadId: string, deps: Pick<OpenDeps, "runCmd" | "t3Bin">): Promise<OpenOwnerLookup> {
  return (async (): Promise<OpenOwnerLookup> => {
    const bare = (id: string) => id.trim().replace(/^mcp:/, "");
    if (resolveThreadId === "" || (coordinatorThreadId !== "" && bare(resolveThreadId) === bare(coordinatorThreadId))) return { kind: "owner", owner: "coordinator" };
    let res: OpenCommandResult;
    try {
      res = await deps.runCmd(deps.t3Bin, ["thread", "show", resolveThreadId, "--messages", "0", "--json"], { timeout: 5000 });
    } catch (err) {
      return { kind: "error", detail: openFirstLine(String((err as Error).message ?? err)) };
    }
    if (res.timedOut) return { kind: "error", detail: "t3 thread show timed out" };
    if (res.code === null) return { kind: "error", detail: "could not run t3 thread show" };
    if (res.code !== 0) {
      if (OPEN_THREAD_GONE.test(`${res.stderr ?? ""}\n${res.stdout ?? ""}`)) return { kind: "owner", owner: "coordinator" };
      return { kind: "error", detail: `t3 thread show exit ${res.code}: ${openFirstLine(res.stderr)}` };
    }
    let thread: any;
    try {
      const data = JSON.parse(String(res.stdout).trim());
      thread = data && typeof data === "object" && data.thread && typeof data.thread === "object" ? data.thread : null;
    } catch {
      return { kind: "error", detail: "t3 thread show did not return JSON" };
    }
    if (!thread) return { kind: "error", detail: "t3 thread show returned no thread" };
    if (thread.settled === true || thread.settledAt || thread.archived === true || thread.archivedAt || thread.deletedAt) return { kind: "owner", owner: "coordinator" };
    return { kind: "owner", owner: resolveThreadId };
  })();
}

function readOpenKeyRows(file: string, key: string): Array<Record<string, unknown>> {
  if (!fs.existsSync(file)) return [];
  const rows: Array<Record<string, unknown>> = [];
  const keyText = JSON.stringify(key);
  for (const line of fs.readFileSync(file, "utf8").split("\n")) {
    if (!line.includes('"open-') || !line.includes(keyText)) continue;
    try {
      const row = JSON.parse(line);
      if (row && typeof row === "object") rows.push(row);
    } catch {
      // a damaged line is skipped
    }
  }
  return rows;
}

function readOpenItemsFile(file: string): { items: Record<string, OpenItem> } {
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (raw && typeof raw === "object" && raw.items && typeof raw.items === "object" && !Array.isArray(raw.items)) return { items: raw.items as Record<string, OpenItem> };
  } catch {
    // no file, or a damaged one: the log rebuilds what it held
  }
  return { items: {} };
}

function writeOpenItemsFile(file: string, nowIso: string, items: Record<string, OpenItem>): void {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify({ version: 1, updatedAt: nowIso, items }, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, file);
}

function openRow(deps: Pick<OpenDeps, "appendWorkflowRow">, action: string, outcome: string, extra: Record<string, unknown> = {}): void {
  try {
    deps.appendWorkflowRow({ workflow: "watchdog-hourly", run: "watchdog-hourly", stage: "open-items", action, outcome, ...extra });
  } catch {
    // a log that cannot be written never changes the scan
  }
}

function openLockAgeMs(lockPath: string, nowMs: number): number {
  try {
    const utc = Date.parse(JSON.parse(fs.readFileSync(lockPath, "utf8")).utc);
    if (Number.isFinite(utc)) return nowMs - utc;
  } catch {
    // an unreadable lock is aged by its file time below
  }
  try {
    return nowMs - fs.statSync(lockPath).mtimeMs;
  } catch {
    return 0;
  }
}

function takeOpenLock(lockPath: string, nowMs: number): string | null {
  fs.mkdirSync(path.dirname(lockPath), { recursive: true });
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const stamp = new Date(nowMs).toISOString();
    try {
      const fd = fs.openSync(lockPath, "wx");
      try {
        fs.writeSync(fd, JSON.stringify({ utc: stamp }) + "\n");
      } finally {
        fs.closeSync(fd);
      }
      return stamp;
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
      if (openLockAgeMs(lockPath, nowMs) <= OPEN_LOCK_STALE_MS) return null;
      fs.rmSync(lockPath, { force: true });
    }
  }
  return null;
}

function releaseOpenLock(lockPath: string, stamp: string): void {
  try {
    const held = JSON.parse(fs.readFileSync(lockPath, "utf8"));
    if (held && held.utc === stamp) fs.rmSync(lockPath, { force: true });
  } catch {
    // no lock, or one that cannot be read
  }
}

function scanOpenPausedRuns(now: number, deps: OpenDeps): Promise<OpenResult> {
  return (async (): Promise<OpenResult> => {
    const nowIso = new Date(now).toISOString();
    const result: OpenResult = { ok: true, detail: "", tracked: 0, sent: 0, carded: 0, cleared: 0 };
    const log = (action: string, outcome: string, extra: Record<string, unknown> = {}) => openRow(deps, action, outcome, { utc: nowIso, ...extra });
    try {
      const { items } = readOpenItemsFile(deps.openItemsPath);
      const mine: Record<string, OpenItem> = {};
      for (const [k, v] of Object.entries(items)) if (v && v.kind === "paused-run") mine[k] = v;

      // 1. paused runs as T3 reports them (a file seam for tests, else the CLI); the strict JSON read fails soft.
      let pausedText = "";
      try {
        if (deps.t3PausedListFile !== "") pausedText = fs.readFileSync(deps.t3PausedListFile, "utf8");
        else {
          const res = await deps.runCmd(deps.t3Bin, ["workflow", "list", "--status", "paused", "--json"], { timeout: 5000 });
          if (res.code !== 0 || res.timedOut) throw new Error(`t3 workflow list exit ${res.code}${res.timedOut ? " (timed out)" : ""}`);
          pausedText = res.stdout;
        }
      } catch (err) {
        log("open-list-error", "skipped-transient", { detail: openFirstLine(String((err as Error).message ?? err)) });
        result.ok = false;
        result.detail = "paused list unavailable";
        return result;
      }
      let paused: PausedRun[];
      try {
        paused = parsePausedRuns(pausedText);
      } catch (err) {
        log("open-list-error", "skipped-transient", { detail: openFirstLine(String((err as Error).message ?? err)) });
        result.ok = false;
        result.detail = "paused list is not JSON";
        return result;
      }
      // A run waiting on an unanswered wrapper question is left out here, as the watchdog always did.
      const pending = deps.pendingAsks();
      paused = paused.filter((r) => (pending.get(`${r.name}|${r.detail}`) ?? 0) <= 0);

      // Nothing paused and nothing tracked: a healthy tick writes nothing and asks nothing more.
      if (paused.length === 0 && Object.keys(mine).length === 0) return result;

      // 2. open decision cards that name an item (a file seam for tests, else the CLI).
      let cards: Map<string, { runId: string; cardKey: string }>;
      try {
        let text = "";
        if (deps.t3QuestionsFile !== "") text = fs.readFileSync(deps.t3QuestionsFile, "utf8");
        else {
          const res = await deps.runCmd(deps.t3Bin, ["workflow", "questions", "--kind", "decision", "--json"], { timeout: 5000 });
          if (res.code !== 0 || res.timedOut) throw new Error(`t3 workflow questions exit ${res.code}${res.timedOut ? " (timed out)" : `: ${openFirstLine(res.stderr)}`}`);
          text = res.stdout;
        }
        cards = parseDecisionCards(text);
      } catch (err) {
        log("open-questions-error", "skipped-transient", { detail: openFirstLine(String((err as Error).message ?? err)) });
        result.ok = false;
        result.detail = "cards unavailable";
        return result;
      }

      const coordinatorThreadId = deps.readThreadId().threadId;

      // 3. inspect every paused run first: its key, its failed step and its owner.
      const showCache = new Map<string, OpenShowResult>();
      const erroredRunIds = new Set<string>();
      const live: Array<{ run: PausedRun; stepName: string; attempts: number; errorLine: string; resolveThreadId: string; key: string; showData: any }> = [];
      const liveKeys = new Set<string>();
      for (const run of paused) {
        const show = classifyShowResult(await deps.runCmd(deps.t3Bin, ["workflow", "show", run.id, "--json"], { timeout: 5000 }));
        showCache.set(run.id, show);
        if (show.kind !== "ok") {
          erroredRunIds.add(run.id);
          log("open-show-error", "skipped-transient", { runId: run.id, detail: show.detail });
          continue;
        }
        const step = extractPausedStep(show.data, run.detail);
        const key = pausedRunKey(run.id, step.stepName);
        liveKeys.add(key);
        live.push({ run, ...step, key, showData: show.data });
      }

      // 4. tracked items that are no longer paused: cleared only when T3 shows it (run ended, run gone, step passed); an error keeps them.
      for (const [key, item] of Object.entries(mine)) {
        if (liveKeys.has(key)) continue;
        if (item.runId && erroredRunIds.has(item.runId)) continue;
        if (!item.runId) continue;
        if (!showCache.has(item.runId)) showCache.set(item.runId, classifyShowResult(await deps.runCmd(deps.t3Bin, ["workflow", "show", item.runId, "--json"], { timeout: 5000 })));
        const verdict = isPausedItemCleared(showCache.get(item.runId)!, stepPartOfKey(key));
        const movedOn = !verdict.cleared && !verdict.error && live.some((e) => e.run.id === item.runId);
        if (verdict.cleared || movedOn) {
          const ageMs = Math.max(0, now - Date.parse(item.firstSeen));
          delete mine[key];
          result.cleared += 1;
          log("open-cleared", "cleared", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, reason: verdict.reason ?? "step-moved", ageMs, carded: item.carded });
        } else if (verdict.error) {
          log("open-show-error", "skipped-transient", { key, runId: item.runId, detail: verdict.error });
        }
      }

      // 5. each live paused run: state, ladder, notices.
      for (const entry of live) {
        try {
          const { run, key, attempts, errorLine, resolveThreadId } = entry;
          const looked = await openOwnerOf(resolveThreadId, coordinatorThreadId, deps);
          const detail = oneLineDetail(entry.stepName, errorLine);
          let item = mine[key];
          const owner = looked.kind === "owner" ? looked.owner : item?.owner ?? resolveThreadId;
          if (looked.kind === "error") log("open-owner-error", "skipped-transient", { key, kind: "paused-run", runId: run.id, itemWorkflow: run.name, owner, detail: looked.detail });
          if (item) {
            item.detail = detail;
            if (looked.kind === "owner") item.owner = owner;
          } else {
            const info = reconstructFromLog(readOpenKeyRows(deps.logPath, key)).get(key);
            if (info && info.firstSeen !== "") {
              item = { kind: "paused-run", key, runId: run.id, workflow: run.name, detail, firstSeen: info.firstSeen, lastStep: info.lastStep, lastStepAt: info.lastStepAt || info.firstSeen, toldPauseCount: info.firstSightState === "delivered" ? Math.max(1, run.pauses) : 0, owner, carded: info.carded };
            } else {
              item = { kind: "paused-run", key, runId: run.id, workflow: run.name, detail, firstSeen: nowIso, lastStep: "seen", lastStepAt: nowIso, toldPauseCount: 0, owner, carded: false };
              log("open-seen", "seen", { key, kind: "paused-run", runId: run.id, itemWorkflow: run.name, owner, ageMs: 0 });
            }
            mine[key] = item;
          }
          if (looked.kind === "error") continue;
          const ageMs = Math.max(0, now - Date.parse(item.firstSeen));
          const currentStep = ladderStep(ageMs);

          const card = cards.get(key);
          if (card) {
            if (!item.carded) {
              item.carded = true;
              result.carded += 1;
              log("open-carded", "carded", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, source: "external", cardKey: card.cardKey, ageMs });
            }
            if (stepRank(currentStep) > stepRank(item.lastStep)) {
              log("open-told", "suppressed", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, step: currentStep, to: [], reason: "suppressed-card-open", ageMs, delivered: false });
              item.lastStep = currentStep;
              item.lastStepAt = nowIso;
            }
            if (run.pauses > item.toldPauseCount) {
              log("open-told", "suppressed", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, step: item.lastStep, to: [], reason: "suppressed-card-open-pause-rise", pauses: run.pauses, ageMs, delivered: false });
              item.toldPauseCount = run.pauses;
            }
            continue;
          }
          if (deps.openDisabled) continue;

          const needsFirstSight = item.toldPauseCount === 0 && item.lastStep === "seen";
          const stepAdvanced = stepRank(currentStep) > stepRank(item.lastStep);
          const pauseRose = !needsFirstSight && run.pauses > item.toldPauseCount;

          const roleOf = (t: { role: string }): "owner" | "coordinator" => (t.role === "coordinator" || item.owner === "coordinator" ? "coordinator" : "owner");
          const deliver = async (targets: Array<{ role: string; threadId: string }>, build: (forCoordinator: boolean) => string, reason: string, step: string, needed = "owner"): Promise<{ reached: boolean }> => {
            const delivered: string[] = [];
            const deliveredRoles: string[] = [];
            const failed: Array<{ role: string; threadId: string; detail: string }> = [];
            let reached = false;
            const unique = targets.filter((t, i) => targets.findIndex((u) => u.threadId === t.threadId) === i);
            for (const t of unique) {
              const role = roleOf(t);
              if (t.threadId === "") {
                failed.push({ role, threadId: "", detail: "no Coordinator thread id" });
                continue;
              }
              const res = await deps.sendToThread(t.threadId, build(role === "coordinator"), Number.isFinite(run.startedAt) ? jobAt(t.threadId, run.startedAt) : undefined);
              if (res.ok) {
                delivered.push(t.threadId);
                deliveredRoles.push(role);
                if (t.role === needed || item.owner === "coordinator") reached = true;
              } else {
                failed.push({ role, threadId: t.threadId, detail: res.detail });
                if (needed === "coordinator" && t.role === needed) break;
              }
            }
            if (delivered.length > 0) log("open-told", "told", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, step, to: delivered, toRoles: deliveredRoles, reason, ageMs, delivered: true, pauses: run.pauses });
            if (failed.length > 0) log("open-told", "delivery-error", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, step, to: [], failedTo: failed, reason, ageMs, delivered: false });
            if (delivered.length > 0) result.sent += 1;
            return { reached };
          };
          const ownerTarget = { role: "owner", threadId: item.owner === "coordinator" ? coordinatorThreadId : item.owner };
          const coordinatorTarget = { role: "coordinator", threadId: coordinatorThreadId };

          if (needsFirstSight && currentStep === "seen") {
            const sent = await deliver([ownerTarget], () => firstSightMessage(item, attempts, run.pauses, false, entry.stepName), "first-sight", "seen");
            if (sent.reached) {
              item.toldPauseCount = Math.max(1, run.pauses);
              item.lastStepAt = nowIso;
            }
          } else if (stepAdvanced) {
            const decide = stepRank(currentStep) >= stepRank("12h") && coordinatorThreadId !== "";
            const targets = stepRank(currentStep) === 1 ? [ownerTarget] : decide ? [coordinatorTarget, ownerTarget] : [ownerTarget, coordinatorTarget];
            const tally = toldTally(item);
            const pauseRose2 = pauseRose ? { attempts, pauses: run.pauses, errorLine } : undefined;
            const sent = await deliver(targets, (forCoordinator) => reminderMessage(item, currentStep, ageMs, tally, { forCoordinator, pauseRose: pauseRose2 }), pauseRose ? "ladder+pause-count-rose" : "ladder", currentStep, decide ? "coordinator" : "owner");
            if (sent.reached) {
              item.lastStep = currentStep;
              item.lastStepAt = nowIso;
              item.toldPauseCount = Math.max(item.toldPauseCount, run.pauses);
            }
          } else if (pauseRose) {
            const sent = await deliver([ownerTarget], () => firstSightMessage(item, attempts, run.pauses, true, entry.stepName), "pause-count-rose", item.lastStep);
            if (sent.reached) {
              item.toldPauseCount = run.pauses;
              item.lastStepAt = nowIso;
            }
          }
        } catch (err) {
          log("open-entry-error", "skipped-transient", { key: entry.key, runId: entry.run.id, detail: openFirstLine(String((err as Error).message ?? err)) });
        }
      }

      // 6. the file: paused-run items only (open-gate tracking is removed).
      writeOpenItemsFile(deps.openItemsPath, nowIso, mine);
      result.tracked = Object.keys(mine).length;
      return result;
    } catch (err) {
      log("open-list-error", "skipped-transient", { detail: openFirstLine(String((err as Error).message ?? err)) });
      return { ok: false, detail: openFirstLine(String((err as Error).message ?? err)), tracked: 0, sent: 0, carded: 0, cleared: 0 };
    }
  })();
}

function processOpenItems(now: number, deps: OpenDeps): Promise<OpenResult> {
  return (async (): Promise<OpenResult> => {
    const lockPath = path.join(path.dirname(deps.openItemsPath), "open-items.lock");
    let stamp: string | null = null;
    try {
      stamp = takeOpenLock(lockPath, now);
    } catch (err) {
      openRow(deps, "open-lock-error", "skipped-transient", { utc: new Date(now).toISOString(), detail: openFirstLine(String((err as Error).message ?? err)) });
      return { ok: false, detail: "open items lock unavailable", tracked: 0, sent: 0, carded: 0, cleared: 0 };
    }
    if (stamp === null) {
      openRow(deps, "open-lock-busy", "skipped-concurrent", { utc: new Date(now).toISOString(), detail: "another scan holds open-items.lock" });
      return { ok: true, detail: "skipped: another scan is running", tracked: 0, sent: 0, carded: 0, cleared: 0 };
    }
    const ownStamp = stamp;
    try {
      return await scanOpenPausedRuns(now, deps);
    } finally {
      releaseOpenLock(lockPath, ownStamp);
    }
  })();
}

export { scanWorkflowFailures, candidateCountOf, scanCandidates, scanThreadsProof, remindLeads, tellCirclesLeads, deliverInstallWakes, ORPHAN_SUBAGENTS_SQL, LEADS_SQL, WILL_WAKE_SQL, watchdogNow, watchdogPaths, deliverNotice, pendingAsks, tellCoordinator, readOpenDecisions, scanOwnIncompleteApproval, warnAllowances, wakeOnSlotOpen, tickPaceCheck, processOpenItems };
