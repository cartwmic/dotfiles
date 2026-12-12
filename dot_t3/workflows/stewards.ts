// Native T3 workflows: 4 standing stewards (x-list, token-efficiency, retro, board-grooming), each on its own durable T3 thread, + 1 crash-aware watchdog (every 10 minutes) (M4, F1.2, F1.3).
// The scout model comes from ~/.config/agent-harness/seat-models.json. Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml inside a journaled step (one-line kill switch).
// An entry may add `hosts: [name, ...]`: it then runs only on a machine whose hostname (STEWARD_HOSTNAME overrides it) is listed; without `hosts:` it runs on any personal host.
// An entry runs only when it also names who approved it and when (`approved_by`, `approved_at: YYYY-MM-DD`); the watchdog alerts on an enabled entry that does not.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, readThreadId, sendToThread } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import type { OwnerCtx } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { gateSendsOn, processOpenItems, trackGates } from "../../.local/share/agent-harness/workflow_clients/stalled-items.ts";

const { workflow, step, agent, daily, every } = T3;

// Every steward asks the owner through `askOwner` (workflow_clients/ask-owner.ts): a notice to the Coordinator thread first, then the card. A bare T3 `ask` is refused by tests/t3-workflows/test_ask_owner.py.
// The thread id is resolved the first time it is needed (an ask or a failed end), never on a routine run, so a healthy scan sends nothing. With no thread id the run still goes on: the notice is
// logged `notify-skipped` and the card says NOT NOTIFIED.
type OwnerHelpers = ReturnType<typeof makeAskOwner>;
function ownerGetter(helpers: OwnerHelpers, run: string) {
  let cached: OwnerCtx | undefined;
  return () =>
    Effect.gen(function* () {
      if (!cached) {
        const t = yield* helpers.resolveThread();
        cached = { run, threadId: t.threadId, threadSource: t.source };
      }
      return cached;
    });
}
// The ends worth telling the Coordinator: a failure the watchdog counts, an unanswered flag, a damaged threads file. A routine end (skipped, quiet, healthy, link-renewed, info-logged) sends nothing.
function isNoticeOutcome(outcome: string): boolean {
  return outcome.endsWith("-failed") || outcome === "failed" || outcome === "flag-timeout" || outcome === "threads-file-corrupt";
}

const APPROVALS_PATH = path.join(
  process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"),
  "agent-harness",
  "schedule-approvals.yaml",
);
const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

// The host list of one schedule entry: `hosts: [a, b]` on one line, or `hosts:` with `- a` lines under it. Returns null when the entry has no `hosts:` key (it runs on any
// personal host), and an empty list when the key is there but names nothing or is not a list this reads, which never matches a host (a damaged list never means "everywhere").
function scheduleHosts(entry: string[]): string[] | null {
  const at = entry.findIndex((l) => /^\s+hosts:/.test(l));
  if (at < 0) return null;
  const unquote = (h: string) => h.trim().replace(/^(["'])(.*)\1$/, "$2").trim().toLowerCase();
  const inline = /^\s+hosts:\s*(.*?)\s*(?:#.*)?$/.exec(entry[at])?.[1] ?? "";
  if (inline.startsWith("[") && inline.endsWith("]")) return inline.slice(1, -1).split(",").map(unquote).filter(Boolean);
  if (inline !== "") return [];
  const listed: string[] = [];
  for (const l of entry.slice(at + 1)) {
    const item = /^\s+-\s+(\S.*?)\s*(?:#.*)?$/.exec(l)?.[1];
    if (item === undefined) break;
    listed.push(unquote(item));
  }
  return listed.filter(Boolean);
}

// One YAML scalar from the text after `key:`: a quoted value is its inside (so `""` is empty and `"a # b"` keeps its `#`); an unquoted one stops at a ` #` comment, and `null` or `~` is empty.
function scalarOf(rest: string): string {
  const quoted = /^(["'])(.*?)\1\s*(?:#.*)?$/.exec(rest.trim());
  if (quoted) return quoted[2].trim();
  const bare = rest.replace(/(^|\s)#.*$/, "").trim();
  return bare === "null" || bare === "~" ? "" : bare;
}

function entryScalar(entry: string[], key: string): string {
  for (const l of entry) {
    const m = new RegExp(`^\\s+${key}:(.*)$`).exec(l);
    if (m) return scalarOf(m[1]);
  }
  return "";
}

// Why a schedule is or is not approved. Checked in this order: `not-found` (no entry), `disabled` (no `enabled: true`), `host-mismatch` (a `hosts:` list without this host),
// then `approval-incomplete` (enabled and on this host, but `approved_by` is empty or missing, or `approved_at` is not a YYYY-MM-DD date). Only `ok` runs.
export type ApprovalReason = "ok" | "not-found" | "disabled" | "host-mismatch" | "approval-incomplete";
export interface ScheduleApproval {
  ok: boolean;
  reason: ApprovalReason;
}
const APPROVED_AT = /^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/;

// Whether schedule `name` is approved to run on host `hostname`: `enabled: true`, and, when the entry has `hosts:`, the hostname is on that list (case ignored), and the entry names who
// approved it and when. An entry without `hosts:` runs on any personal host. With `hosts:` and no hostname given, nothing matches. The whole entry is read before deciding, so key order does not matter.
export function scheduleApproval(raw: string, name: string, hostname?: string): ScheduleApproval {
  const entry: string[] = [];
  let inTarget = false;
  let found = false;
  for (const line of raw.split(/\r?\n/)) {
    const header = line.match(/^  ([A-Za-z0-9_-]+):\s*$/);
    if (header) {
      if (inTarget) break;
      inTarget = header[1] === name;
      found = found || inTarget;
      continue;
    }
    if (inTarget && /^\S/.test(line)) break;
    if (inTarget) entry.push(line);
  }
  if (!found) return { ok: false, reason: "not-found" };
  if (!entry.some((l) => /^\s+enabled:\s*true\s*(?:#.*)?$/.test(l))) return { ok: false, reason: "disabled" };
  const hosts = scheduleHosts(entry);
  if (!(hosts === null || (hostname !== undefined && hosts.includes(hostname.trim().toLowerCase())))) return { ok: false, reason: "host-mismatch" };
  if (entryScalar(entry, "approved_by") === "" || !APPROVED_AT.test(entryScalar(entry, "approved_at"))) return { ok: false, reason: "approval-incomplete" };
  return { ok: true, reason: "ok" };
}

export function isScheduleEnabledInText(raw: string, name: string, hostname?: string): boolean {
  return scheduleApproval(raw, name, hostname).ok;
}

// This machine's name; STEWARD_HOSTNAME replaces it (the tests).
function stewardHostname(): string {
  return process.env.STEWARD_HOSTNAME || os.hostname();
}

function scheduleApprovalNow(name: string): ScheduleApproval {
  try {
    return scheduleApproval(fs.readFileSync(APPROVALS_PATH, "utf8"), name, stewardHostname());
  } catch {
    return { ok: false, reason: "not-found" }; // no readable approvals file: nothing is approved here
  }
}

function isScheduleEnabled(name: string): boolean {
  return scheduleApprovalNow(name).ok;
}

// The `skipped-disabled` row's detail: an entry that is on but has no approver or date says so, so it is not read as a switch-off.
function approvalSkipDetail(reason: ApprovalReason): string {
  return reason === "approval-incomplete" ? "approval incomplete: missing approved_by/approved_at" : `not enabled for host ${stewardHostname()}`;
}

// The one writer of workflows.jsonl. `extra` adds fields to the row and may name a different `action` (the watchdog logs its scans as "watchdog-scan").
// `detailMax` cuts the detail; the watchdog's scan rows pass SCAN_DETAIL_MAX so the full thread and subagent ids in their lines are not cut.
const SCAN_DETAIL_MAX = 4000;
function appendWorkflowLog(name: string, outcome: string, detail = "", extra: Record<string, unknown> = {}, detailMax = 240): void {
  appendWorkflowRow({ workflow: name, action: "scheduled-run", outcome, detail: detail.slice(0, detailMax), ...extra });
}

// A schedule's period, for the watchdog's missed-wake rule (scanMissedWakes). `dailyMs` is one day for a `daily(...)` trigger; `everyMs` is set for an `every(...)` one.
// A steward gated to a weekday or an interval still fires, and logs a skip row, every day, so its period here is one day.
interface SchedulePeriod {
  everyMs?: number;
  dailyMs: number;
}
const DAY_MS = 86_400_000;
const DAILY_SLACK_MS = 2 * 3_600_000;
const DAILY: SchedulePeriod = { dailyMs: DAY_MS };
const everyMs = (ms: number): SchedulePeriod => ({ everyMs: ms, dailyMs: 0 });
const SCHEDULE_PERIODS = new Map<string, SchedulePeriod>();

// Where a model-free check runs from: the steward-checks folder dotfiles deploys (personal profile). STEWARD_CHECKS_DIR replaces it (the tests).
function stewardChecksDir(): string {
  return process.env.STEWARD_CHECKS_DIR || path.join(os.homedir(), ".local/share/steward-checks");
}
// True when the skill's own log has an ok `standing-settle` row for this run id (standing.py writes `action`, `outcome` and `run_id` as a string). A missing or unreadable log, or an empty run id, is false.
function settledThisRun(skill: string, runId: string): boolean {
  if (!runId) return false;
  try {
    const file = path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), skill, "log.jsonl");
    for (const line of fs.readFileSync(file, "utf8").split("\n")) {
      if (!line.trim()) continue;
      try {
        const row = JSON.parse(line);
        if (row && row.action === "standing-settle" && row.outcome === "ok" && String(row.run_id) === runId) return true;
      } catch {
        // a bad line is skipped
      }
    }
  } catch {
    return false;
  }
  return false;
}
// Where a skill's script runs from: the canonical skills folder dotfiles deploys. STEWARD_SKILLS_DIR replaces it (the tests).
function stewardSkillsDir(): string {
  return process.env.STEWARD_SKILLS_DIR || path.join(os.homedir(), ".local/share/agent-harness/canonical/skills");
}
// The python a skill script runs with: the system one (a mise shim on the PATH can refuse to run outside a project). STEWARD_PYTHON_BIN replaces it (the tests).
function pythonBin(): string {
  return process.env.STEWARD_PYTHON_BIN || (fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3");
}
// The PATH a check or a report runs with: ~/.local/bin, the mise command wrappers and the op shim ahead of the daemon's own PATH (a T3 daemon starts with little of it).
function checkPath(): string {
  const home = os.homedir();
  return [path.join(home, ".local/bin"), path.join(home, ".local/share/mise/command-wrappers/bin"), path.join(home, ".local/share/op-shim"), path.join(home, ".local/share/mise/shims"), process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin"].join(":");
}
function nodeBin(): string {
  if (process.env.STEWARD_NODE_BIN) return process.env.STEWARD_NODE_BIN;
  const shim = path.join(os.homedir(), ".local/share/mise/shims/node");
  return fs.existsSync(shim) ? shim : "node";
}

// What runs before a steward wakes a model. A check that says "no" costs no model call; a check that cannot run is a failure (`precheck-failed`), never a silent skip.
type Precheck =
  // A check script in the steward-checks folder: reads a check input on stdin, prints {wake, text, result, error?}. Its check input carries a `run.id`, which the steward's log rows repeat as `run_id`.
  | { kind: "steward-check"; script: string; args: string[]; schedule: string; optional: boolean; timeoutMs: number }
  // ~/.local/bin/mistakes-report: publishes the weekly page and prints its URL. It never wakes a model (as the legacy mistakes-weekly check never woke the lead).
  | { kind: "mistakes-report"; timeoutMs: number }
  // A script of a skill, run as `python3 -I <skills>/<skill>/scripts/<script> <args> --run-id <id>`; its last stdout line is JSON {wake, text, ...} as for a steward-check. A missing script or a non-zero exit is `precheck-failed`.
  | { kind: "skill-script"; skill: string; script: string; args: string[]; timeoutMs: number };

interface StewardSpec {
  name: string;
  // The key in steward-threads.json. Schedules of one family share it (one durable thread), so they must fire at different times; a schedule that can fire alongside another gets its own.
  threadKey: string;
  trigger: unknown;
  period: SchedulePeriod;
  project: string;
  task: string;
  // Added to the task on Mondays (a steward whose weekly run is the daily run plus more).
  mondayTask?: string;
  // Runs only on this local weekday (0 = Sunday ... 6 = Saturday); any other day logs `skipped-weekday` and starts nothing.
  weekday?: number;
  // Runs only when this workflow has no completed run (healthy, flagged, flag-timeout or flag-answered) in the last N days; otherwise logs `skipped-interval`.
  minDaysSinceLastRun?: number;
  // Seat from ~/.config/agent-harness/seat-models.json (default "scout"; Monday retro publishing jobs use "lead").
  seat?: "scout" | "lead";
  // Per-turn timeout string (default "10 minutes"; longer for multi-PR Monday retro jobs).
  timeout?: string;
  precheck?: Precheck;
  // `coordinator`: a reply that is not HEALTHY goes to the Coordinator thread as one plain message (`sendToThread`) and opens no card. `deliverHeader` starts the message (default `<name>:`).
  deliver?: "coordinator";
  deliverHeader?: string;
  // Run once after a delivered message, in its own journaled step: `python3 -I <skills>/<skill>/scripts/<script> <args> --run-id <the precheck's run id>`. A failure logs `ack-failed` and does not fail the run.
  ack?: { skill: string; script: string; args: string[] };
}

const SCRATCH_PROJECT = path.join(os.homedir(), ".t3/scratch");

// One durable T3 thread per steward: its id is kept here so each day's run continues the same thread and the thread is the steward's history.
function stewardThreadsPath(): string {
  return (
    process.env.STEWARD_THREADS_PATH ||
    path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops", "steward-threads.json")
  );
}

// A steward-threads.json that cannot be used is set aside, never dropped and never written over. The copy is named by the first 12 hex digits of the sha256 of its bytes, so the same bytes always
// give the same file: a replayed step or a second call finds it there and does not make another. Bad shapes: not JSON, a root that is not an object (array, number, string, null), and an object with
// some non-string values (the string-valued keys are kept and written back clean, so the next read finds nothing to set aside). `ok` is false when the damaged bytes could not be set aside or the clean
// copy could not be written: the caller must not write over the file then.
interface ThreadsRead {
  map: Record<string, string>;
  ok: boolean;
}

function readStewardThreadsChecked(): ThreadsRead {
  const file = stewardThreadsPath();
  if (!fs.existsSync(file)) return { map: {}, ok: true };
  let bytes: Buffer;
  try {
    bytes = fs.readFileSync(file);
  } catch (err) {
    appendWorkflowLog("stewards", "threads-file-corrupt", `read failed: ${String((err as Error).message ?? err)}`);
    return { map: {}, ok: false };
  }
  let parsed: unknown;
  let parseError = "";
  try {
    parsed = JSON.parse(bytes.toString("utf8"));
  } catch (err) {
    parseError = String((err as Error).message ?? err);
  }
  const isObject = parseError === "" && parsed !== null && typeof parsed === "object" && !Array.isArray(parsed);
  const entries = isObject ? Object.entries(parsed as Record<string, unknown>) : [];
  const map: Record<string, string> = {};
  for (const [k, v] of entries) if (typeof v === "string") map[k] = v;
  if (isObject && Object.keys(map).length === entries.length) return { map, ok: true };

  const why = parseError !== "" ? parseError : !isObject ? "the root is not an object" : "some values are not strings";
  const aside = `${file}.corrupt-${createHash("sha256").update(bytes).digest("hex").slice(0, 12)}`;
  let step = "set the file aside";
  try {
    if (!isObject) {
      if (fs.existsSync(aside)) fs.rmSync(file, { force: true });
      else fs.renameSync(file, aside);
      appendWorkflowLog("stewards", "threads-file-corrupt", `${why}; set aside as ${path.basename(aside)}`);
      return { map: {}, ok: true };
    }
    step = "copy the file aside";
    if (!fs.existsSync(aside)) fs.copyFileSync(file, aside);
    step = "write the clean file";
    writeThreadsFile(file, map);
    appendWorkflowLog("stewards", "threads-file-corrupt", `${why}; kept ${Object.keys(map).length} thread ids, original in ${path.basename(aside)}`);
    return { map, ok: true };
  } catch (err) {
    appendWorkflowLog("stewards", "threads-file-corrupt", `${why}; could not ${step}: ${String((err as Error).message ?? err)}`);
    return { map, ok: false };
  }
}

function readStewardThreads(): Record<string, string> {
  return readStewardThreadsChecked().map;
}

// Temp file in the same folder, then rename over the real one: a reader never sees half a file.
function writeThreadsFile(file: string, map: Record<string, string>): void {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(map, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, file);
}

// Re-read, change one key, write: a save of one key keeps every other key. Returns false (and logs why) when it could not save: damaged bytes that could not be set aside are never written over,
// and a folder that cannot be written (EACCES, EROFS) ends the save, not the run.
function saveStewardThread(name: string, threadId: string): boolean {
  const file = stewardThreadsPath();
  const read = readStewardThreadsChecked();
  if (!read.ok) return false; // already logged; the damaged bytes stay where they are
  try {
    writeThreadsFile(file, { ...read.map, [name]: threadId });
    return true;
  } catch (err) {
    appendWorkflowLog("stewards", "threads-file-corrupt", `could not write the thread file: ${String((err as Error).message ?? err)}`);
    return false;
  }
}

// Whether a steward's reply is the bare all-clear the prompt asks for. Trim it; strip one matching wrapper around the whole reply (`**`, `*`, `__`, `_` or a backtick) and trim again; strip at most one
// trailing `.` or `!` (before or after the wrapper); then it must be exactly HEALTHY or NONE, in any case. An empty reply is healthy. Anything else is a report, and extra words after the token
// ("HEALTHY but X", "HEALTHY - nothing to report") count as one: the prompt says to reply with the bare token, so words after it mean there is something to read.
function unwrapReply(reply: string): string {
  const stripEnd = (t: string) => t.replace(/[.!]$/, "").trim();
  let t = stripEnd(reply.trim());
  for (const w of ["**", "__", "*", "_", "`"]) {
    if (t.length > 2 * w.length && t.startsWith(w) && t.endsWith(w)) {
      t = stripEnd(t.slice(w.length, t.length - w.length).trim());
      break;
    }
  }
  return t;
}
export function isHealthyReply(reply: string): boolean {
  const t = unwrapReply(reply);
  return t === "" || /^(HEALTHY|NONE)$/i.test(t);
}
// A flagged reply that begins with the all-clear word (`HEALTHY but ...`): the false-flag measure, logged on the `flagged` row.
export function startsWithAllClear(reply: string): boolean {
  return /^(HEALTHY|NONE)\b/i.test(unwrapReply(reply));
}

const REPLY_RULE = "Reply HEALTHY if there is nothing to report, otherwise report only what needs Michael, with exact names and sources.";
// Most tasks are read-only scouts; the two Monday retro jobs run on the Lead seat and publish one shartifacts page each. None of them tells a model to run a retired command.
const SCOUT_RULE = "Read-only: change nothing.";
// The Monday retro tasks publish exactly one page on shartifacts (as the legacy retro lead did); everything else stays forbidden.
const PUBLISH_PAGE_RULE = "Edit no repo or file, open no PR; the one page on shartifacts is the only thing you publish.";

const STEWARDS: StewardSpec[] = [
  {
    name: "steward-x-list",
    threadKey: "steward-x-list",
    trigger: daily("06:00"),
    period: DAILY,
    project: SCRATCH_PROJECT,
    // The scan takes about 12 minutes (about 4,000 posts), so the turn needs more than the 10-minute default.
    timeout: "30 minutes",
    task:
      "Daily scan of Michael's X list for bot-phrase candidates: accounts whose recent posts or replies hold the stock bot phrases (repeated phrases, reply-guy templates, crypto or giveaway pitches). " +
      "You have no X tool. Use the x-list tool on this pod, which reads X through a saved login in a headless Chrome. Run it from ~/git/coordinator: `mkdir -p $HOME/tmp/x-scan/$(date +%F) && tools/x-list/x-chrome ensure && XDG_STATE_HOME=$HOME/tmp/x-scan/$(date +%F) node --experimental-strip-types tools/x-list/main.ts scan`. Use a new folder for each day (the date), because the scan never lists an account that is already in an undecided batch in its state folder. " +
      "Run the `mkdir -p` part by itself first, so the folder exists. Then start the rest of that command (from `tools/x-list/x-chrome ensure` on, with the `XDG_STATE_HOME=$HOME/tmp/x-scan/$(date +%F)` prefix, run from ~/git/coordinator) as a background command in one subshell with its output going to a file in the same state folder: `( cd ~/git/coordinator && ... ) > $HOME/tmp/x-scan/$(date +%F)/scan.out 2>&1 &`, and note the process id (`$!`). Then wait for it in this same turn: run `timeout 550 tail --pid=<pid> -f /dev/null` again and again, each call with a tool timeout of 600000 ms. When a wait ends with exit status 124, the 550 seconds ran out and the process is still running, so wait again; when it ends with exit status 0, the process has ended. The scan takes about 12 minutes, so expect at least two waits. Read scan.out only after a wait returns 0, then take the printed lines from it. You must not end your turn, and must not say you will report later, while the process runs: your reply is the result. It prints `scan: <pass id>`, `result:`, `read:` and `candidates: N`. " +
      "When N is above 0, read the `scan-candidate` rows for that pass id in $HOME/tmp/x-scan/<today's date>/x-list/log.jsonl, and for each account give the link https://x.com/<handle>, the matched phrases and one line on why. When N is 0, reply with the bare word NONE and nothing else (no scan id, no counts, no explanation: they are in the log). " +
      "Run only `x-chrome ensure` and `scan`: never run `pass`, `phrase-block`, `phrase-decline`, `enable-blocking` or `import-session`. Read-only: never post, like, follow, block, mute or message; Michael decides what goes on the blocklist. " +
      "If the scan does not finish with `result: done` (Chrome does not start, the login has expired, X stopped it), say so in one line with the reason it printed.",
  },
  {
    name: "steward-x-list-audit",
    threadKey: "steward-x-list",
    trigger: daily("12:00"),
    period: DAILY,
    weekday: 0,
    project: SCRATCH_PROJECT,
    // 40 profile reads at about 8 seconds each, plus the verdicts.
    timeout: "30 minutes",
    task:
      "Weekly audit of the X blocklist (it runs on Sundays): check that the accounts on it really are AI slop or automated. " +
      "You have no X tool. The blocklist is the `settled` entries with `how` = `blocked` in ~/.local/state/x-list/state.json (each has `handle` and `at`). Pick up to 30 handles with the latest `at` that the last audit did not read (the `audit-read` rows of the last run in ~/.local/state/x-chrome/audit-read.jsonl list what it read), plus 10 older ones at random, and write them one per line to $HOME/tmp/x-audit/names.txt (run `mkdir -p $HOME/tmp/x-audit` first). " +
      "Then run from ~/git/coordinator: `tools/x-list/x-chrome ensure && node --experimental-strip-types tools/x-list/main.ts audit-read --handles-file $HOME/tmp/x-audit/names.txt --out $HOME/tmp/x-audit/reads.json`. Start that whole command (from `tools/x-list/x-chrome ensure` on, run from ~/git/coordinator) as a background command in one subshell with its output going to a file in the same state folder: `( cd ~/git/coordinator && ... ) > $HOME/tmp/x-audit/audit.out 2>&1 &` (the folder already exists from the `mkdir -p` above), and note the process id (`$!`). Then wait for it in this same turn: run `timeout 550 tail --pid=<pid> -f /dev/null` again and again, each call with a tool timeout of 600000 ms. When a wait ends with exit status 124, the 550 seconds ran out and the process is still running, so wait again; when it ends with exit status 0, the process has ended. 40 profiles take 5 to 12 minutes, so expect one or two waits. Read audit.out only after a wait returns 0, then take the printed lines from it. You must not end your turn, and must not say you will report later, while the process runs: your reply is the result. " +
      "Read $HOME/tmp/x-audit/reads.json (bio and up to 5 recent posts per handle; read any `note` and `stop`) and give a verdict per name (correct, doubtful, or wrong) with one line on why. " +
      `${SCOUT_RULE} The one exception is the files under $HOME/tmp/x-audit. Run only \`x-chrome ensure\` and \`audit-read\`: never run \`pass\`, \`phrase-block\`, \`phrase-decline\`, \`enable-blocking\` or \`import-session\`, and never block, unblock, follow, like or post; Michael decides what changes. If audit-read stops or cannot reach X, say so in one line with the reason. If every name looks right, reply with the bare word HEALTHY and nothing else; otherwise list only the doubtful and wrong ones.`,
  },
  {
    name: "steward-token-efficiency",
    threadKey: "steward-token-efficiency",
    trigger: daily("08:00"),
    period: DAILY,
    timeout: "30 minutes",
    project: SCRATCH_PROJECT,
    // The `burn-daily` run (burn-check.ts --always) wakes the steward with the reading every morning. The reading is added to the brief when it can be had; without it the steward still runs from session-cost.
    precheck: { kind: "steward-check", script: "burn-check.ts", args: ["--always"], schedule: "burn-daily", optional: true, timeoutMs: 300_000 },
    task:
      "Audit Claude and model token use and the weekly limit burn rate. Run `session-cost` (list-price $/day per seat, last 7 days against the 7 before) and read ~/.local/state/token-efficiency/log.jsonl. " +
      "Read what is there: never run `session-cost --refresh` or the token-efficiency collect.py (agents are refused them, and they load the host). If the `Data collected:` time in the `session-cost` output is old, say how old in your report and report from the data there is. " +
      "If you start any background command anyway, wait for it in this same turn: note its process id, then run `timeout 550 tail --pid=<pid> -f /dev/null` again and again, each call with a tool timeout of 600000 ms. When a wait ends with exit status 124, the 550 seconds ran out and the process is still running, so wait again; when it ends with exit status 0, the process has ended. You must not end your turn, and must not say you will report later, while a process runs: your reply is the result. " +
      "Report only a seat or model whose spend jumped against the prior window, a cache-read or cache-write ratio that fell, or a weekly-limit burn rate that would use the limit up before the week ends, with the numbers and the seat. " +
      "Read-only: change nothing. Reply HEALTHY if the burn rate is on track and nothing jumped.",
  },
  {
    name: "steward-token-burn-rate",
    // Its own thread: it fires every 30 minutes, including at 08:00 beside steward-token-efficiency, and one thread must never get two turns at once.
    threadKey: "steward-token-burn-rate",
    trigger: every("30 minutes"),
    period: everyMs(30 * 60_000),
    project: SCRATCH_PROJECT,
    precheck: { kind: "steward-check", script: "burn-check.ts", args: [], schedule: "burn-rate", optional: false, timeoutMs: 300_000 },
    task:
      "The weekly-limit burn-rate check found a new gap: at the current pace an account's weekly limit runs out before it resets (the check output below has the numbers). " +
      `Say which account, when it runs out against when it resets, and what spend to cut or defer to close the gap (name the seats or workstreams that burn the most). ${SCOUT_RULE} Reply HEALTHY only if the numbers below show no real gap.`,
  },
  {
    name: "steward-retro",
    threadKey: "steward-retro",
    trigger: daily("17:30"),
    period: DAILY,
    project: SCRATCH_PROJECT,
    task:
      "Daily retro of today's agent work: find recurring mistakes and friction (the same correction twice, repeated review findings, failed or stalled runs) " +
      "from ~/.local/state/agent-ops/*.jsonl and today's session records, and from the retro repo ~/git/retro when it has anything newer (its entry point is ~/git/retro/src/retro-cli/main.ts). Read-only: change nothing. Name each pattern with evidence and a suggested fix; otherwise reply NONE.",
    mondayTask:
      "It is Monday: also do the weekly retro over the last 7 days, and say which patterns repeat across days, not only today's. The latest weekly mistakes report URL is in the `steward-retro-mistakes-report` row of ~/.local/state/agent-ops/workflows.jsonl (its detail): read that page too.",
  },
  {
    name: "steward-retro-mistakes-report",
    threadKey: "steward-retro-mistakes-report",
    trigger: daily("07:30"),
    period: DAILY,
    weekday: 1,
    project: SCRATCH_PROJECT,
    // Runs the weekly report and logs the page URL. It never wakes a model, as the legacy mistakes-weekly check never woke the lead; the task is only used if a later change makes the check wake.
    precheck: { kind: "mistakes-report", timeoutMs: 15 * 60_000 },
    task: `Read the weekly mistakes report named below and report the patterns that repeat. ${SCOUT_RULE} Reply NONE if there is nothing new.`,
  },
  {
    name: "steward-retro-token-audit",
    threadKey: "steward-retro-lead",
    trigger: daily("07:00"),
    period: DAILY,
    weekday: 1,
    seat: "lead",
    timeout: "20 minutes",
    project: SCRATCH_PROJECT,
    task:
      "Weekly token audit rerun (Mondays): rerun the audit-1116 scripts in ~/.local/share/steward-checks/audit-1116/ for the 7 days ending now, and post a one-page before/after on shartifacts; put the page link in your reply. " +
      "Follow the run order in that folder's README.md, run each script as `python3 <path>`, and set `AUDIT_OUT` to a scratch folder so nothing is written next to the scripts. \"After\" is the 7 days ending now; \"before\" is the 7 days before that, run with the same scripts and a second `AUDIT_OUT`. " +
      `If the scripts are not on this machine, say so in one line and use \`session-cost\` for the same two windows. ${PUBLISH_PAGE_RULE}`,
  },
  {
    name: "steward-retro-intent-replay",
    threadKey: "steward-retro-lead",
    trigger: daily("08:00"),
    period: DAILY,
    weekday: 1,
    seat: "lead",
    timeout: "60 minutes",
    project: SCRATCH_PROJECT,
    task:
      "Weekly intent replay (Mondays): pick up to 10 PRs merged in the last 7 days that cite asks or touch leads, briefs or permissions. " +
      "For each, generate the Owner intent block with `review-intent` and run one fresh Opus reviewer on its merged head against that block. " +
      "On the personal profile `review-intent` has no ledger: it reads the intent file named by the PR's change record, and exits 2 with the reason when the PR has no record for its merged head or the file is gone; skip such a PR and name it on the page as unreviewable. " +
      "Publish one page of the departures on shartifacts, each with its PR link, and put the page link in your reply. " +
      `${PUBLISH_PAGE_RULE} Reply NONE, and publish no page, if no PR departs from its intent.`,
  },
  {
    name: "steward-obligations",
    threadKey: "steward-obligations",
    trigger: daily("04:00"),
    period: DAILY,
    seat: "lead",
    // One audit is 35 to 60 minutes of helper work on a normal day and up to 3 hours on a busy one.
    timeout: "120 minutes",
    project: SCRATCH_PROJECT,
    // standing.py inputs is the model-free check: it prints `wake: false` when no thread has a new message, nothing is due a re-send and nothing sent is unacknowledged. When it wakes it has already cut every thread.
    precheck: { kind: "skill-script", skill: "auditing-obligations", script: "standing.py", args: ["inputs"], timeoutMs: 600_000 },
    deliver: "coordinator",
    deliverHeader: "steward-obligations: unvouched leads, check live state before acting.",
    ack: { skill: "auditing-obligations", script: "standing.py", args: ["ack"] },
    task:
      "Daily audit of dropped asks and obligations, with the auditing-obligations skill (its scripts are in ~/.local/share/agent-harness/canonical/skills/auditing-obligations/scripts/; read its SKILL.md, step list and `Standing audits` section first). " +
      "Take OUT, the window and the counts from the check output below: standing.py inputs has already cut every thread with new messages and written ADAPT-ARGS.txt, THREADS.tsv, NOT-READ.txt and OPEN-TARGETS.tsv into OUT. You cut nothing yourself. " +
      "1. Save, as JSON per references/inputs.md into OUT/extra/, the shartifacts pages with comments that changed in the window, the pull requests (`gh search prs --owner cartwmic --updated <start>..<end>`) and the Plane items updated in the window. Name anything you could not fetch in OUT/NOT-READ.txt. " +
      "2. Run `python3 -I <skill>/scripts/standing.py carry --out OUT`. " +
      "3. Run adapt_inputs.py with the contents of OUT/ADAPT-ARGS.txt plus one flag for each file in OUT/extra/. Extract with read-only Haiku helpers, giving each OUT/OPEN-TARGETS.tsv: a restated ask reuses the exact target text of an open row. Leave each row's `source` as the `file` or the `origin` from SOURCES.tsv. " +
      "4. Merge the extract output AND OUT/carry.tsv together with merge_obligations.py into OUT/OBLIGATIONS.tsv (settle refuses when a carried row is missing), shard it, and probe every shard with read-only helpers into OUT/VERDICTS.tsv. When there is nothing to extract, merge carry.tsv alone; when there is nothing at all, use `settle --empty`. " +
      "5. Run `python3 -I <skill>/scripts/standing.py settle --out OUT`. On a refusal, fix the cause it names and run it again; never edit the ledger by hand. " +
      "6. Read OUT/NEW.tsv. If it has no rows, reply HEALTHY. Otherwise reply with one summary line (how many new, changed, re-sent; the previous run's cost from the check output, and name it if it is over $40; what could not be read, from NOT-READ.txt) and then each row (id, reason, target, words, verdict, evidence), each marked unvouched, check live state before acting. " +
      "Do not end your turn, and do not reply, until every helper has returned and `standing.py settle` has succeeded: run helpers in the foreground, or wait for every background task; never reply with a progress note. " +
      "Do not vouch or publish a report. Read-only except OUT and the ledger the script keeps: change no repo, thread or Plane item.",
  },
  {
    name: "steward-board-grooming",
    threadKey: "steward-board-grooming",
    trigger: daily("07:00"),
    period: DAILY,
    project: SCRATCH_PROJECT,
    task:
      "Daily board hygiene on GitHub and Plane: stale PRs and issues, items with no owner or no next step, and drift between a PR and its issue. Before you list a GitHub issue, or a Plane item that mirrors one, read the issue's GitHub label names; if it is labelled parked, do not list it until the label is removed. " +
      `Read-only: change nothing. List each item with its link. ${REPLY_RULE}`,
  },
  {
    name: "steward-board-gaps",
    threadKey: "steward-board-grooming",
    trigger: daily("07:20"),
    period: DAILY,
    minDaysSinceLastRun: 3,
    project: SCRATCH_PROJECT,
    task:
      "Review gaps, every third day: find work that is done (a merged PR or a closed Plane item) but has no review and no follow-up ask recorded, and say for each whether a review is needed or why none is. " +
      `${SCOUT_RULE} List each item with its link. ${REPLY_RULE}`,
  },
];
for (const spec of STEWARDS) SCHEDULE_PERIODS.set(spec.name, spec.period);
SCHEDULE_PERIODS.set("link-renew-daily", DAILY);
SCHEDULE_PERIODS.set("steward-retro-principles", DAILY);
SCHEDULE_PERIODS.set("coordinator-clear", everyMs(12 * 3_600_000));

// ---- model-free prechecks ----

interface PrecheckResult {
  status: "wake" | "quiet" | "failed" | "unavailable";
  text: string;
  detail: string;
  // The id the check was given as its `run.id` (0 when the precheck has no check input); the steward's log rows for this run repeat it as `run_id`.
  runId: number;
}

// Runs a command without ever rejecting: a non-zero exit, a hang and a missing program all come back as a code. `timedOut` is true only when execFile killed the child at its timeout, not on a
// maxBuffer overflow (that code is ERR_CHILD_PROCESS_STDIO_MAXBUFFER). A failure with no stderr carries the error's own message, so a caller never gets an empty reason.
function runCommandResult(bin: string, args: string[], opts: { timeout: number; input?: string; cwd?: string; env?: NodeJS.ProcessEnv }): Promise<{ code: number; stdout: string; stderr: string; timedOut: boolean }> {
  return new Promise((resolve) => {
    const child = execFile(bin, args, { timeout: opts.timeout, encoding: "utf8", maxBuffer: 8 * 1024 * 1024, cwd: opts.cwd, env: opts.env }, (err, stdout, stderr) => {
      const code = err ? (typeof (err as { code?: unknown }).code === "number" ? ((err as { code: number }).code) : 1) : 0;
      const e = err as { code?: unknown; killed?: unknown; message?: unknown } | null;
      const timedOut = opts.timeout > 0 && e?.killed === true && e.code !== "ERR_CHILD_PROCESS_STDIO_MAXBUFFER";
      const text = String(stderr ?? "");
      resolve({ code, stdout: String(stdout ?? ""), stderr: e && !text.trim() ? String(e.message ?? "") : text, timedOut });
    });
    child.stdin?.on("error", () => {});
    child.stdin?.end(opts.input ?? "");
  });
}

const lastLineOf = (text: string): string => text.split("\n").map((l) => l.trim()).filter(Boolean).pop() ?? "";

async function runPrecheck(spec: StewardSpec): Promise<PrecheckResult> {
  const pre = spec.precheck!;
  const now = new Date();
  const runId = pre.kind === "steward-check" || pre.kind === "skill-script" ? now.getTime() : 0;
  const fail = (detail: string): PrecheckResult => ({ status: pre.kind === "steward-check" && pre.optional ? "unavailable" : "failed", text: "", detail: detail.slice(0, 240), runId });
  if (pre.kind === "mistakes-report") {
    const bin = process.env.STEWARD_MISTAKES_REPORT_BIN || path.join(os.homedir(), ".local/bin/mistakes-report");
    if (!fs.existsSync(bin)) return fail(`mistakes-report is not installed (${bin})`);
    const r = await runCommandResult(bin, [], { timeout: pre.timeoutMs, env: { ...process.env, PATH: checkPath() } });
    if (r.code !== 0) return fail(lastLineOf(r.stderr) || `mistakes-report exited ${r.code}`);
    const url = lastLineOf(r.stdout);
    if (!/^https?:\/\/\S+$/.test(url)) return fail("mistakes-report printed no page URL (its last line was not one)");
    return { status: "quiet", text: "", detail: url, runId };
  }
  if (pre.kind === "skill-script") {
    const script = path.join(stewardSkillsDir(), pre.skill, "scripts", pre.script);
    if (!fs.existsSync(script)) return fail(`${script} not found`);
    const r = await runCommandResult(pythonBin(), ["-I", script, ...pre.args, "--run-id", String(runId)], { timeout: pre.timeoutMs, env: { ...process.env, PATH: checkPath() } });
    if (r.code !== 0) return fail(`${pre.script} exited ${r.code}: ${lastLineOf(r.stderr)}`);
    const parsed = parseCheckOutput(pre.script, r.stdout, runId, fail);
    // The brief carries the check's text (it names the run folder), so a wake with none is a broken script.
    return parsed.status === "wake" && parsed.text === "" ? fail(`${pre.script} woke the steward with no text`) : parsed;
  }
  const dir = stewardChecksDir();
  const script = path.join(dir, pre.script);
  if (!fs.existsSync(script)) return fail(`${script} not found`);
  const input = JSON.stringify({
    v: 1,
    lead: { id: 0, name: spec.name, type: "steward" },
    schedule: pre.schedule,
    run: { id: runId, occurrence: now.toISOString(), attempt: 1, reason: "scheduled" },
    options: {},
    earlier: [],
  });
  const r = await runCommandResult(nodeBin(), ["--experimental-strip-types", "--disable-warning=ExperimentalWarning", script, ...pre.args], { timeout: pre.timeoutMs, input, cwd: dir, env: { ...process.env, PATH: checkPath() } });
  if (r.code !== 0) return fail(`${pre.script} exited ${r.code}: ${lastLineOf(r.stderr)}`);
  return parseCheckOutput(pre.script, r.stdout, runId, fail);
}

// The last stdout line of a check or a skill script: JSON {wake, text?, error?}. Anything else is a failed check, never a silent skip.
function parseCheckOutput(name: string, stdout: string, runId: number, fail: (detail: string) => PrecheckResult): PrecheckResult {
  let out: { wake?: unknown; text?: unknown; result?: unknown; error?: unknown };
  try {
    out = JSON.parse(lastLineOf(stdout));
  } catch {
    return fail(`${name} printed no JSON`);
  }
  if (typeof out.error === "string" && out.error) return fail(`${name}: ${out.error}`);
  if (typeof out.wake !== "boolean") return fail(`${name} printed no wake flag`);
  const text = typeof out.text === "string" ? out.text.slice(0, 8000) : "";
  return { status: out.wake ? "wake" : "quiet", text, detail: out.wake ? "" : "no wake", runId };
}

const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const COMPLETED_OUTCOME = /^(healthy|flagged|flag-timeout|flag-answered:.*)$/;

// Whether this workflow completed a run in the last `days` days: a row whose outcome says a model turn ran to the end. A skip, a refusal, `turn-failed` or a failed precheck does not reset the window, so a failed run tries again the next day.
// The window is `days` days less 2 hours, so a trigger that drifts a few minutes later each day never slips a run to day four.
function completedWithin(name: string, days: number, now: number): boolean {
  if (!fs.existsSync(LOG_PATH)) return false;
  const since = now - days * DAY_MS + DAILY_SLACK_MS;
  for (const line of readLines(LOG_PATH)) {
    try {
      const row = JSON.parse(line);
      if (row && row.workflow === name && typeof row.outcome === "string" && COMPLETED_OUTCOME.test(row.outcome) && rowTime(row) >= since) return true;
    } catch {
      // not a row
    }
  }
  return false;
}

for (const spec of STEWARDS) {
  const helpers = makeAskOwner(T3, { Effect, Schema, runCommand: runIntentCommand }, { workflow: spec.name });
  workflow(
    spec.name,
    {
      version: 1,
      payload: Schema.Struct({}),
      returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
      triggers: [spec.trigger],
    },
    Effect.fn(function* () {
      // Per run, never shared between runs: a thread id cached in the module would outlive a replaced id.
      const getOwner = ownerGetter(helpers, spec.name);
      // Every way the run can end goes through here: a failure is told to the Coordinator thread, a routine end sends nothing.
      const end = (result: { outcome: string; summary: string }) =>
        Effect.gen(function* () {
          if (isNoticeOutcome(result.outcome)) yield* helpers.notifyRunEnd(yield* getOwner(), { outcome: result.outcome, summary: result.summary });
          return result;
        });
      const gate = yield* step(
        "check-approval",
        { returns: Schema.Struct({ enabled: Schema.Boolean }) },
        Effect.gen(function* () {
          const approval = scheduleApprovalNow(spec.name);
          if (!approval.ok) appendWorkflowLog(spec.name, "skipped-disabled", approvalSkipDetail(approval.reason));
          return { enabled: approval.ok };
        }),
      );
      if (!gate.enabled) {
        return { outcome: "skipped-disabled", summary: "Disabled in schedule-approvals.yaml" };
      }

      // A weekday- or interval-gated steward fires daily and decides here; the skip is logged, so the watchdog still sees the daily row.
      if (spec.weekday !== undefined || spec.minDaysSinceLastRun !== undefined) {
        const due = yield* step(
          "check-due",
          { returns: Schema.Struct({ due: Schema.Boolean, outcome: Schema.String, detail: Schema.String }) },
          Effect.gen(function* () {
            const now = new Date();
            if (spec.weekday !== undefined && now.getDay() !== spec.weekday) {
              const detail = `runs on ${WEEKDAYS[spec.weekday]}s; today is ${WEEKDAYS[now.getDay()]}`;
              appendWorkflowLog(spec.name, "skipped-weekday", detail);
              return { due: false, outcome: "skipped-weekday", detail };
            }
            if (spec.minDaysSinceLastRun !== undefined && completedWithin(spec.name, spec.minDaysSinceLastRun, now.getTime())) {
              const detail = `completed a run within the last ${spec.minDaysSinceLastRun} days`;
              appendWorkflowLog(spec.name, "skipped-interval", detail);
              return { due: false, outcome: "skipped-interval", detail };
            }
            return { due: true, outcome: "", detail: "" };
          }),
        );
        if (!due.due) return { outcome: due.outcome, summary: due.detail };
      }

      // The model-free check, when the steward has one. Quiet: logged, no model. Failed: logged as `precheck-failed` (the watchdog alerts on it), no model. Wake: its text goes into the brief.
      let checkText = "";
      // The rows of the rest of this run repeat the check's run id (`run_id`), so a row in steward-checks.jsonl matches the row of the run that called the check.
      let runExtra: Record<string, unknown> = {};
      if (spec.precheck) {
        const pre = yield* step(
          "run-precheck",
          { returns: Schema.Struct({ status: Schema.String, text: Schema.String, detail: Schema.String, runId: Schema.Number }) },
          Effect.gen(function* () {
            const r = yield* Effect.promise(() => runPrecheck(spec));
            const withRun = r.runId ? { run_id: r.runId } : {};
            if (r.status === "failed") appendWorkflowLog(spec.name, "precheck-failed", r.detail, withRun);
            else if (r.status === "unavailable") appendWorkflowLog(spec.name, "precheck-unavailable", r.detail, withRun);
            else if (r.status === "quiet") appendWorkflowLog(spec.name, "precheck-quiet", r.detail, withRun);
            return r;
          }),
        );
        if (pre.status === "failed") return yield* end({ outcome: "precheck-failed", summary: pre.detail });
        if (pre.status === "quiet") return { outcome: "precheck-quiet", summary: pre.detail };
        checkText = pre.status === "wake" ? pre.text : "";
        if (pre.runId) runExtra = { run_id: pre.runId };
      }

      // The scout seat's model comes from ~/.config/agent-harness/seat-models.json, and the steward's saved thread from steward-threads.json, both read in one journaled step.
      // A missing or invalid ~/.config/agent-harness/seat-models.json ends this run only; the other workflows in this file are not affected.
      const loaded = yield* step(
        "load-steward-thread",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, scoutJson: Schema.String, label: Schema.String, threadId: Schema.String, monday: Schema.Boolean }) },
        Effect.gen(function* () {
          try {
            const seatKey = spec.seat ?? "scout";
            const seatEntry = loadSeatModels()[seatKey];
            const rawId = readStewardThreads()[spec.threadKey];
            const threadId = typeof rawId === "string" ? rawId.trim() : "";
            return { ok: true, detail: "", scoutJson: JSON.stringify(modelOf(seatEntry)), label: seatEntry.label, threadId, monday: new Date().getDay() === 1 };
          } catch (err) {
            const detail = String((err as Error).message ?? err).slice(0, 240);
            appendWorkflowLog(spec.name, "config-failed", detail, runExtra);
            return { ok: false, detail, scoutJson: "", label: "", threadId: "", monday: false };
          }
        }),
      );
      if (!loaded.ok) {
        return yield* end({ outcome: "config-failed", summary: loaded.detail });
      }
      const seatModel = JSON.parse(loaded.scoutJson);
      const seatTitle = spec.seat === "lead" ? "Lead" : "Scout";
      const turnTimeout = spec.timeout ?? "10 minutes";
      // One line that lets the steward report a problem it can work around, then carry on (agent-report writes one line to a log; nobody answers it). RUN and STAGE are single-quoted, a `'` inside escaped.
      const shq = (v: string) => "'" + v.split("'").join("'\\''") + "'";
      const reportLine = `If something blocks or hampers you and you can still go on (a tool fails, this brief is wrong, a limit is too tight, access is missing), run \`agent-report ${shq(spec.name)} 'run-steward' ${spec.seat ?? "scout"} "one line"\`, then keep working. Whatever it prints, carry on; do not stop or ask. Nothing answers it; it is read later.`;
      const brief = `Seat: ${seatTitle} — ${loaded.label}\n${spec.task}${loaded.monday && spec.mondayTask ? ` ${spec.mondayTask}` : ""}\n\n${reportLine}${checkText ? `\n\nCheck output:\n${checkText}` : ""}`;
      const fresh = { project: spec.project, model: seatModel, title: spec.name, brief, timeout: turnTimeout };

      // Continue the saved thread.
      // - If the turn failed on a live thread (`reused.thread` is attached, e.g. turn timeout or transient provider error),
      //   keep the saved threadId, log `turn-failed`, and stop without spawning a second thread.
      // - Only when the thread itself could not be started (`!reused.thread`, e.g. deleted thread) fall back to `run-steward-new-thread`.
      // - A new thread is saved as soon as it exists, whether or not its first turn worked (`agent.try` hands the thread back on a failed turn), so a failed first turn never leaves
      //   no saved thread and a fresh one on the next run. `thread-saved` is logged inside the journaled save step, once per new thread (a resumed run does not re-run a finished step).
      //   It is not a failure outcome (`isWorkflowFailureOutcome`) and not in `COMPLETED_OUTCOME`, so the watchdog and `completedWithin` ignore it.
      let res: { value?: unknown; thread?: { threadId?: string } } | undefined;
      if (loaded.threadId) {
        const reused = yield* agent.try("run-steward", { thread: { threadId: loaded.threadId }, brief, timeout: turnTimeout });
        if (reused.outcome === "done") {
          res = reused;
        } else if (reused.thread?.threadId) {
          const reason = String(reused.reason ?? "turn failed");
          yield* step(
            "log-turn-failed",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              appendWorkflowLog(spec.name, "turn-failed", reason, { ...runExtra, threadKey: spec.threadKey, threadId: loaded.threadId });
              return { ok: true };
            }),
          );
          return yield* end({ outcome: "failed", summary: reason.slice(0, 500) });
        } else {
          yield* step(
            "log-thread-lost",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              appendWorkflowLog(spec.name, "thread-reuse-failed", reused.reason, runExtra);
              return { ok: true };
            }),
          );
        }
      }
      let freshRes: { outcome: string; reason?: unknown; value?: unknown; thread?: { threadId?: string } } | undefined;
      if (!res) {
        freshRes = yield* agent.try(loaded.threadId ? "run-steward-new-thread" : "run-steward", fresh);
        if (freshRes.outcome === "done") res = freshRes;
      }

      const threadId = String((res ?? freshRes)?.thread?.threadId ?? "");
      yield* step(
        "save-steward-thread",
        { returns: Schema.Struct({ saved: Schema.Boolean }) },
        Effect.gen(function* () {
          if (!threadId || threadId === loaded.threadId) return { saved: false };
          const saved = saveStewardThread(spec.threadKey, threadId);
          if (saved) appendWorkflowLog(spec.name, "thread-saved", `key=${spec.threadKey} thread=${threadId}`, { ...runExtra, threadKey: spec.threadKey, threadId });
          return { saved };
        }),
      );
      if (!res && freshRes) {
        const reason = String(freshRes.reason ?? "turn failed");
        yield* step(
          "log-first-turn-failed",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "turn-failed", reason, { ...runExtra, threadKey: spec.threadKey, ...(threadId ? { threadId } : {}) });
            return { ok: true };
          }),
        );
        return yield* end({ outcome: "failed", summary: reason.slice(0, 500) });
      }

      const reply = String(res?.value ?? "").trim();
      const needsAttention = reply.length > 0 && !isHealthyReply(reply);
      if (!needsAttention) {
        yield* step(
          "log-result",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "healthy", reply, runExtra);
            return { ok: true };
          }),
        );
        return { outcome: "healthy", summary: reply.slice(0, 500) };
      }

      // The finding is logged in its own step BEFORE the owner is asked: a flag nobody answers must still leave its record and must not hold the run open forever.
      yield* step(
        "log-flagged",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog(spec.name, "flagged", reply, { ...runExtra, ...(startsWithAllClear(reply) ? { healthyPrefix: true } : {}) });
          return { ok: true };
        }),
      );
      // `deliver: "coordinator"`: one plain message to the Coordinator thread, no card. The send and the ack are two journaled steps, so a replay after a crash between them runs only the ack and never sends twice.
      // A failed send returns directly: `end()` would send a second notice to the thread whose send just failed (the watchdog alerts on the `-failed` outcome).
      if (spec.deliver === "coordinator") {
        // A steward with an ack sends only after its settle ran for THIS run. Without that row the reply is a progress note, not a finding: nothing is sent or acked, and the `incomplete` row is the record
        // (`incomplete` is not a notice outcome, so no second message goes out; the next run's check still sees the unacked findings). The check is journaled, so a replay returns the same answer.
        if (spec.ack) {
          const settleSkill = spec.ack.skill;
          const settleRunId = String(runExtra.run_id ?? "");
          const settled = yield* step(
            "check-settled",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              const ok = settledThisRun(settleSkill, settleRunId);
              if (!ok) appendWorkflowLog(spec.name, "incomplete", "standing.py settle did not complete for this run; nothing was sent", runExtra);
              return { ok };
            }),
          );
          if (!settled.ok) return { outcome: "incomplete", summary: "standing.py settle did not complete for this run; nothing was sent" };
        }
        const sent = yield* step(
          "deliver-coordinator",
          { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String }) },
          Effect.gen(function* () {
            const coordinator = readThreadId().threadId;
            if (!coordinator) {
              appendWorkflowLog(spec.name, "deliver-failed", "no Coordinator thread id; nothing was sent", runExtra);
              return { ok: false, detail: "no Coordinator thread id; nothing was sent" };
            }
            const res = yield* Effect.promise(() => sendToThread(runIntentCommand, coordinator, `${spec.deliverHeader ?? `${spec.name}:`}\n\n${reply}`));
            if (!res.ok) {
              appendWorkflowLog(spec.name, "deliver-failed", res.detail, { ...runExtra, route: res.route });
              return { ok: false, detail: res.detail };
            }
            appendWorkflowLog(spec.name, "delivered", `sent to the Coordinator thread (${res.route})`, { ...runExtra, route: res.route });
            return { ok: true, detail: "" };
          }),
        );
        if (!sent.ok) return { outcome: "deliver-failed", summary: sent.detail.slice(0, 500) };
        if (spec.ack) {
          const ack = spec.ack;
          yield* step(
            "ack-coordinator",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              const script = path.join(stewardSkillsDir(), ack.skill, "scripts", ack.script);
              const r = yield* Effect.promise(() => runCommandResult(pythonBin(), ["-I", script, ...ack.args, "--run-id", String(runExtra.run_id ?? "")], { timeout: 120_000, env: { ...process.env, PATH: checkPath() } }));
              if (r.code !== 0) appendWorkflowLog(spec.name, "ack-failed", `${ack.script} exited ${r.code}: ${lastLineOf(r.stderr)}`.slice(0, 240), runExtra);
              return { ok: r.code === 0 };
            }),
          );
        }
        return { outcome: "flagged", summary: reply.slice(0, 500) };
      }
      const flagOpt = yield* helpers.askOwner(
        "steward-flag",
        {
          title: `${spec.name}: ${reply.slice(0, 140)}`,
          timeout: "4 hours",
          choices: [
            { value: "ack", description: "Acknowledge" },
            { value: "investigate", description: "Needs follow-up", requireReason: true },
          ],
        },
        yield* getOwner(),
      );
      if (Option.isNone(flagOpt)) {
        yield* step(
          "log-flag-timeout",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "flag-timeout", "no answer to steward-flag within 4 hours", runExtra);
            return { ok: true };
          }),
        );
        return yield* end({ outcome: "flag-timeout", summary: reply.slice(0, 500) });
      }
      const choice = String(flagOpt.value.choice ?? "");
      yield* step(
        "log-flag-answer",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog(spec.name, `flag-answered:${choice}`, String(flagOpt.value.reason ?? flagOpt.value.note ?? ""), runExtra);
          return { ok: true };
        }),
      );
      return { outcome: "flagged", summary: reply.slice(0, 500) };
    }),
  );
}

// ---- link-renew-daily: renews the T3 links this host holds before they expire (replaces the coordinator's lead-renew) ----

const LINK_RENEW_TIMEOUT_MS = 10 * 60_000;
function linkRenewBin(): string {
  return process.env.STEWARD_LINK_RENEW_BIN || path.join(os.homedir(), ".local/bin/t3-link-renew");
}

const linkHelpers = makeAskOwner(T3, { Effect, Schema, runCommand: runIntentCommand }, { workflow: "link-renew-daily" });

workflow(
  "link-renew-daily",
  {
    version: 1,
    payload: Schema.Struct({}),
    returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
    triggers: [daily("05:15")],
  },
  Effect.fn(function* () {
    const name = "link-renew-daily";
    const linkOwner = ownerGetter(linkHelpers, name);
    const gate = yield* step(
      "check-approval",
      { returns: Schema.Struct({ enabled: Schema.Boolean }) },
      Effect.gen(function* () {
        const approval = scheduleApprovalNow(name);
        if (!approval.ok) appendWorkflowLog(name, "skipped-disabled", approvalSkipDetail(approval.reason));
        return { enabled: approval.ok };
      }),
    );
    if (!gate.enabled) return { outcome: "skipped-disabled", summary: "Disabled in schedule-approvals.yaml" };

    // Runs t3-link-renew (no model): it renews each link within 10 days of its expiry and prints one JSON object. Every link gets its own row: `link-renewed:<link>`, `link-not-due`, or `link-renew-failed`
    // (which matches the watchdog's failure rule, so an alert follows within one scan). A missing script, a hang or output that is not JSON is one `link-renew-failed` row.
    const done = yield* step(
      "renew-links",
      { returns: Schema.Struct({ failed: Schema.Number, renewed: Schema.Number, summary: Schema.String }) },
      Effect.gen(function* () {
        const bin = linkRenewBin();
        const r = yield* Effect.promise(() => (fs.existsSync(bin) ? runCommandResult(bin, ["--json"], { timeout: LINK_RENEW_TIMEOUT_MS }) : Promise.resolve({ code: 127, stdout: "", stderr: `${bin} not found`, timedOut: false })));
        let results: Array<Record<string, unknown>> | undefined;
        try {
          const parsed = JSON.parse(lastLineOf(r.stdout));
          if (Array.isArray(parsed?.results)) results = parsed.results;
        } catch {
          // handled below
        }
        if (!results) {
          const detail = (lastLineOf(r.stderr) || lastLineOf(r.stdout) || `exited ${r.code}`).slice(0, 200);
          appendWorkflowLog(name, "link-renew-failed", detail);
          return { failed: 1, renewed: 0, summary: detail };
        }
        let failed = 0;
        let renewed = 0;
        let notDue = 0;
        for (const row of results) {
          const link = String(row.link ?? "?");
          if (row.outcome === "renewed") {
            renewed += 1;
            appendWorkflowLog(name, `link-renewed:${link}`, `expires ${String(row.expires_at ?? "?")}`);
          } else if (row.outcome === "not-due") {
            notDue += 1;
          } else {
            failed += 1;
            appendWorkflowLog(name, "link-renew-failed", `${link}: ${String(row.reason ?? row.outcome ?? "failed")}`);
          }
        }
        if (notDue > 0 && failed === 0 && renewed === 0) appendWorkflowLog(name, "link-not-due", `${notDue} link(s), none within 10 days of expiry`);
        // A non-zero exit with no failed row (an unreadable config) must not read as healthy.
        if (r.code !== 0 && failed === 0) {
          appendWorkflowLog(name, "link-renew-failed", (lastLineOf(r.stderr) || `exited ${r.code}`).slice(0, 200));
          failed = 1;
        }
        return { failed, renewed, summary: `${renewed} renewed, ${notDue} not due, ${failed} failed` };
      }),
    );
    const linkResult = { outcome: done.failed > 0 ? "link-renew-failed" : done.renewed > 0 ? "link-renewed" : "link-not-due", summary: done.summary };
    if (isNoticeOutcome(linkResult.outcome)) yield* linkHelpers.notifyRunEnd(yield* linkOwner(), linkResult);
    return linkResult;
  }),
);

// ---- steward-retro-principles: the weekly design-principle tier report (no model; Mondays) ----
// Reads origin/main (git archive into a temp folder, removed in finally), runs its rule_tiers.py report, and sends the Coordinator one message only when a principle
// lags or has no owning check. It opens no owner card. Every run logs one row to workflows.jsonl: skipped-disabled, skipped-weekday, principles-ok,
// principles-flagged, report-failed or deliver-failed.
const PRINCIPLES_TIMEOUT_MS = 5 * 60_000;
// STEWARD_CHEZMOI_REPO replaces the dotfiles checkout (the tests point it at a fixture repo).
const chezmoiRepo = (): string => process.env.STEWARD_CHEZMOI_REPO || path.join(os.homedir(), ".local/share/chezmoi");
const PRINCIPLES_LINE = /^Principles: lag (\d+) of cap (\d+); unchecked: (.*)$/m;

workflow(
  "steward-retro-principles",
  {
    version: 1,
    payload: Schema.Struct({}),
    returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
    triggers: [daily("07:45")],
  },
  Effect.fn(function* () {
    const name = "steward-retro-principles";
    const gate = yield* step(
      "check-approval",
      { returns: Schema.Struct({ enabled: Schema.Boolean }) },
      Effect.gen(function* () {
        const approval = scheduleApprovalNow(name);
        if (!approval.ok) appendWorkflowLog(name, "skipped-disabled", approvalSkipDetail(approval.reason));
        return { enabled: approval.ok };
      }),
    );
    if (!gate.enabled) return { outcome: "skipped-disabled", summary: "Disabled in schedule-approvals.yaml" };

    const today = new Date();
    if (today.getDay() !== 1) {
      const detail = `runs on Mondays; today is ${WEEKDAYS[today.getDay()]}`;
      appendWorkflowLog(name, "skipped-weekday", detail);
      return { outcome: "skipped-weekday", summary: detail };
    }

    // Runs rule_tiers.py from origin/main's own tree (its REPO is the folder it runs from). The only writes are that temp folder and the one log line `report` appends.
    const report = yield* step(
      "report-principles",
      { returns: Schema.Struct({ ok: Schema.Boolean, text: Schema.String }) },
      Effect.gen(function* () {
        const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "rule-tiers-main-"));
        try {
          const fail = (detail: string) => ({ ok: false, text: detail.slice(0, 200) });
          const fetched = yield* Effect.promise(() => runCommandResult("git", ["-C", chezmoiRepo(), "fetch", "-q", "origin", "main"], { timeout: PRINCIPLES_TIMEOUT_MS }));
          if (fetched.code !== 0) return fail(`git fetch failed: ${lastLineOf(fetched.stderr) || fetched.code}`);
          const tar = path.join(tmp, "main.tar");
          const archived = yield* Effect.promise(() => runCommandResult("git", ["-C", chezmoiRepo(), "archive", "--format=tar", "-o", tar, "origin/main"], { timeout: PRINCIPLES_TIMEOUT_MS }));
          if (archived.code !== 0) return fail(`git archive failed: ${lastLineOf(archived.stderr) || archived.code}`);
          const extracted = yield* Effect.promise(() => runCommandResult("tar", ["-xf", tar, "-C", tmp], { timeout: PRINCIPLES_TIMEOUT_MS }));
          if (extracted.code !== 0) return fail(`tar failed: ${lastLineOf(extracted.stderr) || extracted.code}`);
          const ran = yield* Effect.promise(() => runCommandResult("python3", [path.join(tmp, "tests/vouch/rule_tiers.py"), "report"], { timeout: PRINCIPLES_TIMEOUT_MS }));
          if (ran.code !== 0) return fail(`rule_tiers.py report exited ${ran.code}: ${lastLineOf(ran.stderr) || lastLineOf(ran.stdout)}`);
          return { ok: true, text: ran.stdout };
        } finally {
          fs.rmSync(tmp, { recursive: true, force: true });
        }
      }),
    );
    if (!report.ok) {
      appendWorkflowLog(name, "report-failed", report.text);
      return { outcome: "report-failed", summary: report.text };
    }

    const found = PRINCIPLES_LINE.exec(report.text);
    if (!found) {
      appendWorkflowLog(name, "report-failed", "no Principles: line in the report output");
      return { outcome: "report-failed", summary: "no Principles: line in the report output" };
    }
    const [line, lag, cap, unchecked] = [found[0], Number(found[1]), found[2], found[3]];
    if (lag === 0 && unchecked === "none") {
      appendWorkflowLog(name, "principles-ok", `lag ${lag} of cap ${cap}; unchecked: none`);
      return { outcome: "principles-ok", summary: line };
    }

    const block = report.text.slice(report.text.indexOf("\nprinciples: ") + 1);
    const message = `${name}: weekly design-principle tier report.\n\n${block.trimEnd()}`;
    const sent = yield* step(
      "deliver-coordinator",
      { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String }) },
      Effect.gen(function* () {
        const coordinator = readThreadId().threadId;
        if (!coordinator) return { ok: false, detail: "no Coordinator thread id; nothing was sent" };
        const res = yield* Effect.promise(() => sendToThread(runIntentCommand, coordinator, message));
        return { ok: res.ok, detail: res.ok ? "sent" : res.detail };
      }),
    );
    if (!sent.ok) {
      appendWorkflowLog(name, "deliver-failed", sent.detail);
      return { outcome: "deliver-failed", summary: sent.detail };
    }
    appendWorkflowLog(name, "principles-flagged", `lag ${lag} of cap ${cap}; unchecked: ${unchecked}`);
    return { outcome: "principles-flagged", summary: line };
  }),
);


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

interface Candidates {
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
  details: string[];
}

function emptyCandidates(): Candidates {
  return { agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, stalledThreads: 0, threadCheckFailures: 0, threadCheckStreak: 0, orphanSubagents: 0, stewardFaults: 0, churnAlerts: 0, churnTargets: 0, threadsInfo: "", stewardsInfo: "", churnInfo: "", quietInfo: "", quietThreads: 0, quietToJudge: 0, quietItems: [], quietLeft: [], details: [] };
}

const PLANE_SYNC_SOURCES = ["github", "ticktick"];
const PLANE_SYNC_FAILURE_STREAK = 2;
const PLANE_SYNC_STALE_MS = 6 * 3_600_000;
const PLANE_SYNC_TAIL_BYTES = 512 * 1024;
const LINK_EXPIRY_ALERT_MS = 5 * 86_400_000;

// Gate tracking (gate mover B1): records every open gate in open-items.json and sends nothing. Run inside scan-recent-logs; the result is the optional `gates` field.
async function trackGatesNow(): Promise<{ ran: boolean; ok: boolean; trackedAt: string; waitingThreads: string[] }> {
  const p = watchdogPaths();
  const r = await trackGates(Date.now(), {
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
function watchdogPaths() {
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
    ledgerBin: process.env.WATCHDOG_LEDGER_BIN || path.join(os.homedir(), ".local/share/coordinator/pane-bin/ledger"),
    kubectlBin: process.env.WATCHDOG_KUBECTL_BIN || "kubectl",
    opBin: process.env.WATCHDOG_OP_BIN || "op",
    // Open items (S1): the shared file, and two test seams for T3's paused-run list and decision-card list (a file instead of `t3 workflow ... --json`).
    openItemsPath: path.join(path.dirname(LOG_PATH), "open-items.json"),
    t3PausedListFile: process.env.WATCHDOG_T3_PAUSED_LIST_FILE || "",
    t3QuestionsFile: process.env.WATCHDOG_T3_QUESTIONS_FILE || "",
  };
}

// The number that decides between "healthy" and an alert. It is the only place that decides it.
function candidateCountOf(c: Candidates): number {
  return (c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0) + c.workflowFailures + c.crashedRuns + c.traceErrors + c.planeSyncFailures + c.planeSyncStale + c.linksExpiring + c.missedWakes + c.incompleteApprovals + c.stalledThreads + c.threadCheckFailures + c.orphanSubagents + c.stewardFaults + c.churnAlerts;
}

function readLines(file: string): string[] {
  return fs.readFileSync(file, "utf8").split("\n").filter((line) => line.trim());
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

// A JSONL row's time in ms, or NaN.
function rowTime(row: Record<string, unknown>): number {
  return Date.parse(String(row.utc ?? ""));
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
}

function readAlerted(file: string): Alerted {
  const empty: Alerted = { plane: {}, planeStale: "", wake: {}, link: {}, seen: {}, approval: {}, runs: {}, rows: {}, agentCheck: "", threads: {}, threadFailStreak: 0, orphans: {}, stewards: {}, churn: {}, failures: {}, quiet: {}, quietTries: {} };
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return empty;
    const map = (v: unknown): Record<string, string> => {
      const out: Record<string, string> = {};
      if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
      return out;
    };
    return { plane: map(raw.plane), planeStale: typeof raw.planeStale === "string" ? raw.planeStale : "", wake: map(raw.wake), link: map(raw.link), seen: map(raw.seen), approval: map(raw.approval), runs: map(raw.runs), rows: map(raw.rows), agentCheck: typeof raw.agentCheck === "string" ? raw.agentCheck : "", threads: map(raw.threads), threadFailStreak: Number.isInteger(raw.threadFailStreak) && raw.threadFailStreak >= 0 ? raw.threadFailStreak : 0, orphans: map(raw.orphans), stewards: map(raw.stewards), churn: map(raw.churn), failures: map(raw.failures), quiet: quietMap(raw.quiet), quietTries: triesMap(raw.quietTries) };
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
function readTailRows(file: string, bytes: number): Record<string, unknown>[] {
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
  if (!isScheduleEnabled("plane-sync") || !fs.existsSync(file)) return;
  const rows = readTailRows(file, PLANE_SYNC_TAIL_BYTES);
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

// "Any missed steward wake". Every schedule this host has approved and enabled (SCHEDULE_PERIODS says how often each fires) must have a workflows.jsonl row newer than its period plus slack
// (a daily one: 26 hours; an `every` one: 1.5 periods). A weekday- or interval-gated steward logs a skip row every day, so its period is one day. A workflow with no row at all gets the same grace from
// the first scan that saw it approved. A miss counts once per last row (so one miss is one alert) and clears when the workflow is on time again.
function scanMissedWakes(now: number, alerted: Alerted, found: Candidates): void {
  let raw: string;
  try {
    raw = fs.readFileSync(APPROVALS_PATH, "utf8");
  } catch {
    return; // no approvals file: nothing is approved here
  }
  const host = stewardHostname();
  const entries = [...raw.matchAll(/^  ([A-Za-z0-9_-]+):\s*$/gm)].map((m) => m[1]);
  const names = entries.filter((n) => SCHEDULE_PERIODS.has(n) && isScheduleEnabledInText(raw, n, host));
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
    const period = SCHEDULE_PERIODS.get(name)!;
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
    const raw = fs.readFileSync(APPROVALS_PATH, "utf8");
    const p = watchdogPaths();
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

function watchdogEnvFile(): Record<string, string> {
  const out: Record<string, string> = {};
  try {
    const file = path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "agent-harness", "watchdog.env");
    for (const line of fs.readFileSync(file, "utf8").split("\n")) {
      const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
      if (m) out[m[1]] = scalarOf(m[2]);
    }
  } catch {
    // no file: nothing is set there
  }
  return out;
}
const watchdogSetting = (name: string): string => (process.env[name] ?? "").trim() !== "" ? String(process.env[name]).trim() : (watchdogEnvFile()[name] ?? "");
// Off only when the process env or the file says exactly 0: the two are read together, so setting either one is enough.
const watchdogCheckOff = (name: "STEWARD_WATCHDOG_THREADS" | "STEWARD_WATCHDOG_K8S" | "STEWARD_WATCHDOG_CHURN" | "STEWARD_WATCHDOG_QUIET" | "STEWARD_WATCHDOG_OPEN"): boolean => (process.env[name] ?? "").trim() === "0" || (watchdogEnvFile()[name] ?? "").trim() === "0";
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
async function scanThreads(dbPath: string, sqliteBin: string, alerted: Alerted, found: Candidates): Promise<string> {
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
    const stalled = await sqliteRows(bin, dbPath, STALLED_THREADS_SQL(mins));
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

// Check (b): the four Kubernetes Discord stewards, read with the view-only kubeconfig. The kubeconfig is fetched at tick time into a 0600 file in a private folder, deleted afterwards, and never logged
// (a failure is logged by its exit code only). Where kubectl or op is absent the check is skipped quietly: the op shim that stands in on a host without 1Password exits 127, which also counts as absent.
interface K8sStewardSpec { name: string; namespace: string; kind: "deployment" | "statefulset"; workload: string }
const K8S_STEWARDS: K8sStewardSpec[] = [
  { name: "media-steward", namespace: "media-steward", kind: "statefulset", workload: "media-steward-bridge" },
  { name: "homelab-steward", namespace: "homelab-steward", kind: "deployment", workload: "homelab-steward" },
  { name: "budget-steward", namespace: "budget-steward", kind: "deployment", workload: "budget-steward" },
  { name: "spotify-steward", namespace: "spotify-steward", kind: "deployment", workload: "agent-pod" },
];
const KUBECONFIG_REF = "op://developer/homelab-bot/kubeconfig";
const K8S_TIMEOUT_MS = 30_000;
// A pod younger than this is mid-rollout: its readiness is not judged yet, and the steward's alerts stay as they were. A restart storm is a crash-looping container, or 3 or more restarts with the last one inside the window.
const K8S_ROLLOUT_MS = 5 * 60_000;
const K8S_STORM_RESTARTS = 3;
const K8S_STORM_WINDOW_MS = 30 * 60_000;

interface StewardState { line: string; faults: Map<string, string>; rolling: boolean; unread: boolean }

// One steward's state from `kubectl get <workload>,pods -o json` for its namespace. The pods are the ones the workload's own selector picks, so a backup Job's pod in the same namespace is left out.
function stewardState(spec: K8sStewardSpec, json: unknown, now: number): StewardState {
  const faults = new Map<string, string>();
  const items = Array.isArray((json as { items?: unknown })?.items) ? ((json as { items: Record<string, any>[] }).items) : [];
  const wl = items.find((i) => String(i.kind ?? "").toLowerCase() === spec.kind && i.metadata?.name === spec.workload);
  if (!wl) {
    faults.set(`${spec.name}|missing`, `${spec.name}: ${spec.kind} ${spec.workload} is not in namespace ${spec.namespace}`);
    return { line: `${spec.name}=missing`, faults, rolling: false, unread: false };
  }
  const desired = Number(wl.spec?.replicas ?? 1);
  const ready = Number(wl.status?.readyReplicas ?? 0);
  const wanted: Record<string, string> = wl.spec?.selector?.matchLabels ?? {};
  const pods = items.filter((i) => i.kind === "Pod" && Object.entries(wanted).every(([k, v]) => i.metadata?.labels?.[k] === v));
  const age = (p: Record<string, any>) => now - Date.parse(String(p.metadata?.creationTimestamp ?? ""));
  const rolling = pods.some((p) => age(p) < K8S_ROLLOUT_MS);
  let restarts = 0;
  let storm = "";
  const notReady: string[] = [];
  for (const p of pods) {
    const cs: Record<string, any>[] = p.status?.containerStatuses ?? [];
    const readyCond = (p.status?.conditions ?? []).find((c: Record<string, any>) => c.type === "Ready")?.status === "True";
    if (!rolling && (p.status?.phase !== "Running" || !readyCond || cs.some((c) => !c.ready))) notReady.push(`${p.metadata?.name} is ${p.status?.phase ?? "unknown"}${readyCond ? "" : ", not Ready"}`);
    for (const c of cs) {
      restarts += Number(c.restartCount ?? 0);
      const last = Date.parse(String(c.lastState?.terminated?.finishedAt ?? ""));
      if (c.state?.waiting?.reason === "CrashLoopBackOff" || (Number(c.restartCount ?? 0) >= K8S_STORM_RESTARTS && now - last < K8S_STORM_WINDOW_MS)) storm ||= `${p.metadata?.name}/${c.name} restarted ${c.restartCount} times (last ${Number.isFinite(last) ? Math.round((now - last) / 60_000) + " min ago" : "unknown"})`;
    }
  }
  if (!rolling) {
    if (ready === 0) faults.set(`${spec.name}|zero-ready`, `${spec.name}: 0 of ${desired} replicas ready`);
    else if (ready < desired) faults.set(`${spec.name}|short`, `${spec.name}: ${ready} of ${desired} replicas ready`);
    if (notReady.length > 0) faults.set(`${spec.name}|pod`, `${spec.name}: ${notReady.join("; ")}`);
  }
  if (storm) faults.set(`${spec.name}|restarts`, `${spec.name}: restart storm, ${storm}`);
  return { line: `${spec.name}=${ready}/${desired} ${rolling ? "rolling-out" : faults.size > 0 ? "FAULT" : "ok"} pods=${pods.length} restarts=${restarts}`, faults, rolling, unread: false };
}

async function scanStewards(opBin: string, kubectlBin: string, alerted: Alerted, found: Candidates, now: number): Promise<string> {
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
  const unknownLines = K8S_STEWARDS.map((s) => `${s.name}=unknown`);
  let dir = "";
  try {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), "watchdog-kube-"));
    const file = path.join(dir, "kubeconfig");
    const got = await runCommandResult(op, ["read", KUBECONFIG_REF], { timeout: K8S_TIMEOUT_MS, env });
    if (got.code === 127) return "skipped: no op on this host"; // the shim that stands in for 1Password says it is not installed
    if (got.code !== 0 || !got.stdout.trim()) return cluster(`op read exited ${got.code}`, unknownLines);
    fs.writeFileSync(file, got.stdout, { mode: 0o600 });
    const states = await Promise.all(
      K8S_STEWARDS.map(async (spec): Promise<StewardState> => {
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
    const unreadNames = K8S_STEWARDS.filter((_, i) => states[i].unread).map((s) => s.name);
    // The faults of a steward that could not be read, or is mid-rollout, are left as they were: only a steward read cleanly can clear or raise its own.
    const current = new Map<string, string>();
    K8S_STEWARDS.forEach((spec, i) => {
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
  const current = fs.existsSync(LOG_PATH) ? churnTargets(readTailRows(LOG_PATH, PENDING_TAIL_BYTES), now, churnLimits()) : new Map<string, Churn>();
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

// Reads the ledger's open asks and workstreams. A missing binary changes nothing; a run that fails or prints anything but two JSON arrays is `failed` and skips nothing.
async function ledgerOpenOwnerRefs(ledgerBin: string): Promise<{ refs: Set<string>; failed: boolean }> {
  const bin = findOnPath(ledgerBin);
  if (!bin) return { refs: new Set(), failed: false };
  const opts = { timeout: LEDGER_TIMEOUT_MS, env: { ...process.env, PATH: checkPath() } };
  const [asksRun, workstreamsRun] = await Promise.all([
    runCommandResult(bin, ["list", "asks", "--state", "open", "--json"], opts),
    runCommandResult(bin, ["list", "workstreams", "--json"], opts),
  ]);
  if (asksRun.timedOut || asksRun.code !== 0 || workstreamsRun.timedOut || workstreamsRun.code !== 0) return { refs: new Set(), failed: true };
  let parsed: [unknown, unknown];
  try {
    parsed = [JSON.parse(asksRun.stdout), JSON.parse(workstreamsRun.stdout)];
  } catch {
    return { refs: new Set(), failed: true };
  }
  const [asks, workstreams] = parsed;
  if (!Array.isArray(asks) || !Array.isArray(workstreams)) return { refs: new Set(), failed: true };
  return { refs: openOwnerWaitRefs(asks, workstreams), failed: false };
}

// The collector. Read-only against the database; it changes only the in-memory `alerted` it is given (the caller saves it). Off, or a failed query, changes nothing.
// Order, fixed: select, compute each thread's step, forget the entries whose thread left or has a new message, drop the threads waiting on the owner (open asks in the ledger), drop the ones already judged at this key, drop the ones waiting to retry, sort longest-quiet first, then cap at 20 (so judged and failing threads never fill the slots).
async function collectQuiet(now: number, dbPath: string, sqliteBin: string, ledgerBin: string, alerted: Alerted, found: Candidates): Promise<void> {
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
    if (!THREAD_ID_RE.test(threadId) || !Number.isFinite(at)) continue;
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
    const ledger = await ledgerOpenOwnerRefs(ledgerBin);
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
    const p = watchdogPaths();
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
          const sent = await sendToThread(runIntentCommand, coordinator, noticeText);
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

// Scans the sources. Nothing throws: a source that cannot be read is itself a crash of the watchdog's own check, so it counts as one (fail closed).
async function scanCandidates(now: number): Promise<Candidates> {
  const p = watchdogPaths();
  const cutoff = now - WATCHDOG_WINDOW_MS;
  const found = emptyCandidates();
  const alerted = readAlerted(p.alertedPath);
  const alertedBefore = JSON.stringify(alerted);
  pruneFailures(alerted, now); // before the scans, outside every file check: a key with no log is pruned too, and a pruned key is not refreshed by the row that re-arms it
  const crash = (what: string, err: unknown) => {
    found.crashedRuns += 1;
    found.details.push(`${what}: ${String((err as Error).message ?? err).split("\n")[0]}`);
  };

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
      const own = (row: Record<string, unknown>) => row.workflow === "watchdog-hourly" && row.stage === "ask-owner";
      const r = scanJsonl(
        LOG_PATH,
        cutoff,
        (row) => typeof row.outcome === "string" && isWorkflowFailureOutcome(row.outcome) && !own(row),
        (row) => `${row.workflow ?? "?"} ${row.stage ? row.stage + " " : ""}${row.outcome}`,
        { alerted, prefix: "failure", repeatKey: failureKey },
      );
      found.workflowFailures = r.count;
      found.details.push(...r.details);
      found.notifyFailures = scanJsonl(
        LOG_PATH,
        cutoff,
        (row) => !own(row) && (row.outcome === "notify-thread-failed" || (row.stage === "ask-owner" && row.outcome === "notify-failed")),
        () => "",
        { alerted, prefix: "notify", repeatKey: failureKey },
      ).count;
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
  else found.threadsInfo = await scanThreads(p.t3Db, p.sqliteBin, alerted, found).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 9. the four Kubernetes Discord stewards
  if (watchdogCheckOff("STEWARD_WATCHDOG_K8S")) found.stewardsInfo = "off";
  else found.stewardsInfo = await scanStewards(p.opBin, p.kubectlBin, alerted, found, now).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 10. quiet threads (model-free: the judge step asks the model about the new ones)
  await collectQuiet(now, p.t3Db, p.sqliteBin, p.ledgerBin, alerted, found).catch((err) => {
    found.quietInfo = `failed: ${String((err as Error).message ?? err).split("\n")[0].slice(0, 160)}`;
  });

  pruneRows(alerted, cutoff);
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
  return found;
}

// A manual proof run (`t3 workflow start --key <new key> --input '{"proof":{"t3Db":"...","alertedPath":"..."}}' watchdog-hourly`): only the thread check, against a scratch database and its own dedupe file under the
// temp folder, so the real alerted file is untouched and triage is never called. Both paths must sit under the temp folder.
const underTmp = (file: string): boolean => {
  const root = path.resolve(os.tmpdir()) + path.sep;
  return path.resolve(file).startsWith(root);
};
async function scanThreadsProof(proof: { t3Db: string; alertedPath: string }, now: number = Date.now()): Promise<Candidates> {
  const found = emptyCandidates();
  if (!underTmp(proof.t3Db) || !underTmp(proof.alertedPath)) {
    found.threadsInfo = `refused: proof paths must be under ${os.tmpdir()}`;
    return found;
  }
  const p = watchdogPaths();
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
    c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? `${c.agentCheckErrors} agent-check errors in the last hour` : "",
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
    const { triageBin } = watchdogPaths();
    const { notifyFailures: _notifyFailures, threadCheckStreak: _threadCheckStreak, threadsInfo: _threadsInfo, stewardsInfo: _stewardsInfo, churnTargets: _churnTargets, churnInfo: _churnInfo, quietInfo: _quietInfo, quietThreads: _quietThreads, quietToJudge: _quietToJudge, quietItems: _quietItems, quietLeft: _quietLeft, ...forTriage } = c; // the triage helper takes the counts it knows and nothing else (the readiness lines and the standing churn count are for the scan row)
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

// Crash-aware watchdog (every 10 minutes). Zero model calls when the deterministic scan finds nothing; the scan is always logged before anything can pause the run.
const watchdogHelpers = makeAskOwner(T3, { Effect, Schema, runCommand: runIntentCommand }, { workflow: "watchdog-hourly" });
export { runText as runCommand, scanCandidates, scanThreadsProof, judgeQuiet, quietSteps, quietStepOf, processOpenItems };
workflow(
  "watchdog-hourly",
  {
    version: 1,
    payload: Schema.Struct({ proof: Schema.optionalKey(Schema.Struct({ t3Db: Schema.String, alertedPath: Schema.String })) }),
    returns: Schema.Struct({ outcome: Schema.String, errorsLastHour: Schema.Number, candidateCount: Schema.Number, triage: Schema.String }),
    triggers: [every("10 minutes")],
  },
  Effect.fn(function* (payload: { proof?: { t3Db: string; alertedPath: string } }) {
    const check = yield* step(
      "scan-recent-logs",
      {
        returns: Schema.Struct({
          enabled: Schema.Boolean,
          errorsLastHour: Schema.Number,
          workflowFailures: Schema.Number,
          crashedRuns: Schema.Number,
          notifyFailures: Schema.Number,
          traceErrors: Schema.Number,
          planeSyncFailures: Schema.Number,
          planeSyncStale: Schema.Number,
          linksExpiring: Schema.Number,
          missedWakes: Schema.Number,
          incompleteApprovals: Schema.Number,
          candidateCount: Schema.Number,
          details: Schema.String,
          // Added with the thread and steward checks; optional so a run journaled before them still replays.
          stalledThreads: Schema.optionalKey(Schema.Number),
          threadCheckFailures: Schema.optionalKey(Schema.Number),
          orphanSubagents: Schema.optionalKey(Schema.Number),
          stewardFaults: Schema.optionalKey(Schema.Number),
          churnAlerts: Schema.optionalKey(Schema.Number),
          // Added with the quiet-thread check: ids only (never message text), optional so a run journaled before it still replays.
          quietItems: Schema.optionalKey(Schema.Array(Schema.Struct({ threadId: Schema.String, msgId: Schema.String, step: Schema.Number, quietMinutes: Schema.Number }))),
          proof: Schema.optionalKey(Schema.Boolean),
          // Added with gate tracking (B1): optional, so a run journaled before it replays with `gates` undefined, which callers read as { ran: false }.
          gates: Schema.optionalKey(Schema.Struct({ ran: Schema.Boolean, ok: Schema.Boolean, trackedAt: Schema.String, waitingThreads: Schema.Array(Schema.String) })),
        }),
      },
      Effect.gen(function* () {
        const watchdogApproval = scheduleApprovalNow("watchdog-hourly");
        if (!watchdogApproval.ok) {
          appendWorkflowLog("watchdog-hourly", "skipped-disabled", approvalSkipDetail(watchdogApproval.reason));
          // An incomplete approval of the watchdog itself is alerted (once), because no other workflow watches it.
          const own = watchdogApproval.reason === "approval-incomplete" ? scanOwnIncompleteApproval() : undefined;
          if (own && candidateCountOf(own) > 0) {
            return { enabled: true, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: own.incompleteApprovals, candidateCount: candidateCountOf(own), details: own.details.join("\n") };
          }
          return { enabled: false, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, candidateCount: 0, details: "" };
        }
        if (payload?.proof) {
          const proofFound = yield* Effect.promise(() => scanThreadsProof(payload.proof!));
          const proofCount = candidateCountOf(proofFound);
          appendWorkflowLog("watchdog-hourly", "proof", proofFound.details.join("; "), { action: "watchdog-scan-proof", threads: proofFound.threadsInfo, stalledThreads: proofFound.stalledThreads, threadCheckFailures: proofFound.threadCheckFailures, threadCheckStreak: proofFound.threadCheckStreak, orphanSubagents: proofFound.orphanSubagents, quiet: proofFound.quietInfo, quietThreads: proofFound.quietThreads, quietToJudge: proofFound.quietToJudge, candidateCount: proofCount  }, SCAN_DETAIL_MAX);
          return { enabled: true, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, candidateCount: proofCount, details: proofFound.details.join("\n"), stalledThreads: proofFound.stalledThreads, threadCheckFailures: proofFound.threadCheckFailures, orphanSubagents: proofFound.orphanSubagents, stewardFaults: 0, quietItems: proofFound.quietItems, proof: true };
        }
        // Gate tracking (B1) runs after the proof return above, so a proof run never touches the real open-items.json.
        const gatesTracked = yield* Effect.promise(() => trackGatesNow());
        const found = yield* Effect.promise(() => scanCandidates(Date.now()));
        const candidateCount = candidateCountOf(found);
        // Logged here, inside the scan, so a run that later pauses or waits on a question has still left its record.
        appendWorkflowLog("watchdog-hourly", candidateCount > 0 ? "candidates" : "quiet", found.details.join("; "), {
          action: "watchdog-scan",
          agentCheckErrors: found.agentCheckErrors,
          workflowFailures: found.workflowFailures,
          crashedRuns: found.crashedRuns,
          notifyFailures: found.notifyFailures,
          traceErrors: found.traceErrors,
          planeSyncFailures: found.planeSyncFailures,
          planeSyncStale: found.planeSyncStale,
          linksExpiring: found.linksExpiring,
          missedWakes: found.missedWakes,
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          threadCheckStreak: found.threadCheckStreak,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          churnTargets: found.churnTargets,
          churnAlerts: found.churnAlerts,
          threads: found.threadsInfo,
          stewards: found.stewardsInfo,
          churn: found.churnInfo || "ok",
          quiet: found.quietInfo || "ok",
          quietThreads: found.quietThreads,
          quietToJudge: found.quietToJudge,
          candidateCount,
        }, SCAN_DETAIL_MAX);
        return {
          enabled: true,
          errorsLastHour: found.agentCheckErrors,
          workflowFailures: found.workflowFailures,
          crashedRuns: found.crashedRuns,
          notifyFailures: found.notifyFailures,
          traceErrors: found.traceErrors,
          planeSyncFailures: found.planeSyncFailures,
          planeSyncStale: found.planeSyncStale,
          linksExpiring: found.linksExpiring,
          missedWakes: found.missedWakes,
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          churnAlerts: found.churnAlerts,
          candidateCount,
          details: found.details.join("\n"),
          quietItems: found.quietItems,
          gates: gatesTracked,
        };
      }),
    );

    if (!check.enabled) {
      return { outcome: "skipped-disabled", errorsLastHour: 0, candidateCount: 0, triage: "skipped" };
    }

    // The quiet-thread judge: after the scan and before every early return, so it runs on ticks with no hard fault and is not held up by an owner card. It runs only when the scan found threads new to judge,
    // so a healthy tick makes no model call. judgeQuiet never rejects: a failure is a row and the threads are tried again next tick.
    const quietItems = check.quietItems ?? [];
    if (quietItems.length > 0) {
      const watchdogPathsNow = watchdogPaths();
      yield* step(
        "judge-quiet-threads",
        { returns: Schema.Struct({ judged: Schema.Number, handoffs: Schema.Number, errors: Schema.Number, notice: Schema.String }) },
        Effect.gen(function* () {
          return yield* Effect.promise(() =>
            judgeQuiet(Date.now(), quietItems.map((i) => ({ threadId: i.threadId, msgId: i.msgId, step: i.step, quietMinutes: i.quietMinutes })), {
              t3Db: payload?.proof ? payload.proof.t3Db : watchdogPathsNow.t3Db,
              alertedPath: payload?.proof ? payload.proof.alertedPath : watchdogPathsNow.alertedPath,
              proof: payload?.proof !== undefined,
            }),
          );
        }),
      );
    }

    // A proof run (see scanThreadsProof) ends here: no triage, no question, and no change to the real alerted file.
    if (check.proof) return { outcome: "proof", errorsLastHour: 0, candidateCount: check.candidateCount, triage: "skipped" };

    // Open items (S1): paused runs are told to their owner, laddered, and carded at 12 h here, outside the candidate count. Only a complete scan reaches this step (the incomplete-approval
    // branch above leaves `quietItems` out). processOpenItems never throws; a failure is a row and a result, so this step cannot pause the watchdog.
    if (check.quietItems !== undefined) {
      const p = watchdogPaths();
      yield* step(
        "process-open-items",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, tracked: Schema.Number, sent: Schema.Number, carded: Schema.Number, cleared: Schema.Number }) },
        Effect.gen(function* () {
          return yield* Effect.promise(() =>
            processOpenItems(Date.now(), {
              runCmd: runIntentCommand,
              sendToThread: (threadId: string, message: string) => sendToThread(runIntentCommand, threadId, message),
              readThreadId: () => readThreadId(),
              appendWorkflowRow,
              logPath: LOG_PATH,
              openItemsPath: p.openItemsPath,
              t3Bin: p.t3Bin,
              t3PausedListFile: p.t3PausedListFile,
              t3QuestionsFile: p.t3QuestionsFile,
              pendingAsks,
              openDisabled: watchdogCheckOff("STEWARD_WATCHDOG_OPEN"),
              gatesOn: gateSendsOn(process.env.STEWARD_WATCHDOG_GATES, watchdogEnvFile().STEWARD_WATCHDOG_GATES),
            }),
          );
        }),
      );
    }

    if (check.candidateCount === 0) {
      yield* step(
        "log-healthy",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "healthy", `errors=${check.errorsLastHour}`);
          return { ok: true };
        }),
      );
      return { outcome: "healthy", errorsLastHour: check.errorsLastHour, candidateCount: 0, triage: "skipped" };
    }

    const found: Candidates = {
      agentCheckErrors: check.errorsLastHour,
      workflowFailures: check.workflowFailures,
      crashedRuns: check.crashedRuns,
      notifyFailures: check.notifyFailures,
      traceErrors: check.traceErrors,
      planeSyncFailures: check.planeSyncFailures,
      planeSyncStale: check.planeSyncStale,
      linksExpiring: check.linksExpiring,
      missedWakes: check.missedWakes,
      incompleteApprovals: check.incompleteApprovals,
      stalledThreads: check.stalledThreads ?? 0,
      threadCheckFailures: check.threadCheckFailures ?? 0,
      threadCheckStreak: 0,
      orphanSubagents: check.orphanSubagents ?? 0,
      stewardFaults: check.stewardFaults ?? 0,
      churnAlerts: check.churnAlerts ?? 0,
      churnTargets: 0,
      threadsInfo: "",
      stewardsInfo: "",
      churnInfo: "",
      quietInfo: "",
      quietThreads: 0,
      quietToJudge: 0,
      quietItems: [],
      quietLeft: [],
      details: check.details ? check.details.split("\n") : [],
    };
    const triage = yield* step(
      "semantic-triage",
      { returns: Schema.Struct({ ok: Schema.Boolean, severity: Schema.String, summary: Schema.String, action: Schema.String, detail: Schema.String }) },
      Effect.gen(function* () {
        return yield* Effect.promise(() => runTriage(found));
      }),
    );

    // On a triage failure the alert keeps the deterministic summary: the candidates never shrink to "healthy".
    const deterministic = summarizeCandidates(found);

    // An `[info]` stop that suggests `ack` is logged, not asked: the owner is not interrupted for what the triage called routine (a run that failed and was already told to the Coordinator, say).
    // Four things are never quiet: a triage that failed (the guard needs its verdict), an info verdict that suggests more than an ack, a notice that could not be delivered or a run that had no thread to tell,
    // and a churning workflow target (the scan has already remembered it, so a quiet log here would lose the alert for good).
    // `workflowFailures` and `crashedRuns` are not guards: a routine `*-failed` run end is most of what an info stop is made of, and old paused runs kept `crashedRuns` above zero on every scan, so
    // gating on it opened an `[info, suggests ack]` card on every scan. The count is still logged on the row. A failed run the triage calls worse than info is not an info stop, so it still asks.
    if (triage.ok && triage.severity === "info" && triage.action === "ack" && check.notifyFailures === 0 && (check.churnAlerts ?? 0) === 0) {
      yield* step(
        "log-info-stop",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "info-logged", `${triage.summary} | ${deterministic}`, {
            candidateCount: check.candidateCount,
            workflowFailures: check.workflowFailures,
            crashedRuns: check.crashedRuns,
            notifyFailures: check.notifyFailures,
            triageSeverity: triage.severity,
            triageAction: triage.action,
          });
          return { ok: true };
        }),
      );
      return { outcome: "info-logged", errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount, triage: "ok" };
    }

    const title = triage.ok
      ? `Watchdog [${triage.severity}, suggests ${triage.action}]: ${triage.summary}`
      : `Watchdog (triage unavailable): ${deterministic}`;
    const watchdogOwner = yield* ownerGetter(watchdogHelpers, "watchdog-hourly")();
    const choiceOpt = yield* watchdogHelpers.askOwner(
      "watchdog-alert",
      {
        title: title.slice(0, 280),
        choices: [
          { value: "ack", description: "Acknowledge" },
          { value: "investigate", description: "Needs follow-up", requireReason: true },
          { value: "disable-all", description: "Disable all checks (`agent-check mode all off`)" },
        ],
      },
      watchdogOwner,
    );
    const choice = Option.isSome(choiceOpt) ? choiceOpt.value.choice : "timeout";
    yield* step(
      "handle-watchdog-choice",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        let disableDetail = "";
        let disableOk = true;
        if (choice === "disable-all") {
          const { agentCheckBin } = watchdogPaths();
          // The promise never rejects (Effect.promise turns a rejection into a defect): the failure comes back as a message.
          const failure = yield* Effect.promise(async () => {
            try {
              if (!fs.existsSync(agentCheckBin)) throw new Error(`${agentCheckBin} not found`);
              await runText(agentCheckBin, ["mode", "all", "off"], { timeout: 5_000 });
              return "";
            } catch (err) {
              return String((err as Error).message ?? err).split("\n")[0] || "failed";
            }
          });
          if (failure) {
            disableOk = false;
            disableDetail = ` disable-all failed: ${failure}`;
          }
        }
        appendWorkflowLog("watchdog-hourly", `alerted:${choice}`, `${deterministic}${disableDetail}`, {
          candidateCount: check.candidateCount,
          triageOk: triage.ok,
          ...(triage.ok ? { triageSeverity: triage.severity, triageAction: triage.action } : { triageError: triage.detail }),
          ...(choice === "disable-all" ? { disableOk } : {}),
        });
        return { ok: true };
      }),
    );
    return { outcome: `alerted:${choice}`, errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount, triage: triage.ok ? "ok" : "failed" };
  }),
);
