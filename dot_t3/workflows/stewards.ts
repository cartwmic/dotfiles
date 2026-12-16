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
            const res = yield* Effect.promise(() => deliverNotice("coordinator-reply", coordinator, `${spec.deliverHeader ?? `${spec.name}:`}\n\n${reply}`));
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
  // Hard signals (Trust 2.2a): repeat plan failures and unreadable sources. Counted as candidates, never triaged down.
  planRepeatFlagged: number;
  // planRepeatNew: the flags whose count is new or changed this scan. Only those are hard signals for the card, so a standing flag raises no second card.
  planRepeatNew: number;
  sourceErrors: number;
  // obl open (L1 input): sources read, and items in them. Not a liveness flag.
  livenessSources: number;
  // I1 observability: each liveness source's status in this scan (obl=ok|missing|error, ledger=ok|missing|error), or not-read when the switch is off.
  sourceStatus: string;
  livenessItems: number;
  // Hard signals (Trust 2.2a). Triage cannot downgrade them. waiverNew is the refusals that are new or changed this scan: only those are hard signals, so a refusal that stands is reported in the scan result
  // and log on every scan, but raises no second alert. waiverRefused counts every refusal standing this scan.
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
  return { sourceStatus: "obl=not-read ledger=not-read", livenessSources: 0, livenessItems: 0, livenessFlagged: 0, waiverRefused: 0, waiverNew: 0, readbackFailures: 0, cardReadbackFailures: 0, cardNoticeFailures: 0, planRepeatFlagged: 0, planRepeatNew: 0, sourceErrors: 0, agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, stalledThreads: 0, threadCheckFailures: 0, threadCheckStreak: 0, orphanSubagents: 0, stewardFaults: 0, churnAlerts: 0, churnTargets: 0, threadsInfo: "", stewardsInfo: "", churnInfo: "", quietInfo: "", quietThreads: 0, quietToJudge: 0, quietItems: [], quietLeft: [], details: [] };
}

const PLANE_SYNC_SOURCES = ["github", "ticktick"];
const PLANE_SYNC_FAILURE_STREAK = 2;
const PLANE_SYNC_STALE_MS = 6 * 3_600_000;
const PLANE_SYNC_TAIL_BYTES = 512 * 1024;
const LINK_EXPIRY_ALERT_MS = 5 * 86_400_000;

// Gate tracking (gate mover B1): records every open gate in open-items.json and sends nothing. Run inside scan-recent-logs; the result is the optional `gates` field.
async function trackGatesNow(): Promise<{ ran: boolean; ok: boolean; trackedAt: string; waitingThreads: string[] }> {
  const p = watchdogPaths();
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
    oblBin: process.env.WATCHDOG_OBL_BIN || "obl",
    // Open items (S1): the shared file, and two test seams for T3's paused-run list and decision-card list (a file instead of `t3 workflow ... --json`).
    openItemsPath: path.join(path.dirname(LOG_PATH), "open-items.json"),
    t3PausedListFile: process.env.WATCHDOG_T3_PAUSED_LIST_FILE || "",
    t3QuestionsFile: process.env.WATCHDOG_T3_QUESTIONS_FILE || "",
  };
}

// The number that decides between "healthy" and an alert. It is the only place that decides it.
// Standing flags (planRepeatFlagged, waiverRefused) are on the scan row, not here: only new or changed ones count. A fresh waiver refusal is already in livenessFlagged, so it is counted once.
function candidateCountOf(c: Candidates): number {
  return (c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0) + c.workflowFailures + c.crashedRuns + c.traceErrors + c.planeSyncFailures + c.planeSyncStale + c.linksExpiring + c.missedWakes + c.incompleteApprovals + c.stalledThreads + c.threadCheckFailures + c.orphanSubagents + c.stewardFaults + c.churnAlerts + c.planRepeatNew + c.sourceErrors + c.livenessFlagged + (c.readbackFailures - c.cardReadbackFailures);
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
  // L1 liveness: obl item id -> the evidence (missing-handoff and its tasks) last alerted. An unchanged flag raises no second notice.
  liveness: Record<string, string>;
  // L4: obl item id -> the time its hold was first seen (ISO), kept when the item has no created_at. The 24-hour cap runs from it.
  holdAnchor: Record<string, string>;
  // L2-L3: obl or ledger item id -> when its flag was first seen (ISO), and -> when its one Main escalation was attempted (ISO).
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
  const empty: Alerted = { liveness: {}, holdAnchor: {}, liveSince: {}, mainEscalated: {}, plane: {}, planeStale: "", wake: {}, link: {}, seen: {}, approval: {}, runs: {}, rows: {}, agentCheck: "", threads: {}, threadFailStreak: 0, orphans: {}, stewards: {}, churn: {}, failures: {}, quiet: {}, quietTries: {}, repeat: {}, repeatSince: {}, repeatMain: {}, repeatRuns: {}, deliveries: [], falseAlerts: {}, liveFalse: {}, cohort: {}, prepBuffer: {}, dayCounts: {}, incomplete: {}, reportedDay: "", repeatScanAt: "" };
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return empty;
    const map = (v: unknown): Record<string, string> => {
      const out: Record<string, string> = {};
      if (v && typeof v === "object" && !Array.isArray(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
      return out;
    };
    // Start from the raw file so a key this reader does not name yet (repeatSince, repeatMain, falseAlerts) survives every load and save.
    return { ...raw, liveness: map(raw.liveness), holdAnchor: map(raw.holdAnchor), liveSince: map(raw.liveSince), mainEscalated: map(raw.mainEscalated), deliveries: Array.isArray(raw.deliveries) ? raw.deliveries : [], repeat: map(raw.repeat), repeatSince: map(raw.repeatSince), repeatMain: map(raw.repeatMain), repeatRuns: runIdMap(raw.repeatRuns), falseAlerts: map(raw.falseAlerts), liveFalse: isoMap(raw.liveFalse), cohort: cohortMap(raw.cohort), prepBuffer: isoMap(raw.prepBuffer), dayCounts: countMap(raw.dayCounts), incomplete: map(raw.incomplete), reportedDay: typeof raw.reportedDay === "string" && DAY_KEY.test(raw.reportedDay) ? raw.reportedDay : "", repeatScanAt: isIso(raw.repeatScanAt) ? raw.repeatScanAt : "", plane: map(raw.plane), planeStale: typeof raw.planeStale === "string" ? raw.planeStale : "", wake: map(raw.wake), link: map(raw.link), seen: map(raw.seen), approval: map(raw.approval), runs: map(raw.runs), rows: map(raw.rows), agentCheck: typeof raw.agentCheck === "string" ? raw.agentCheck : "", threads: map(raw.threads), threadFailStreak: Number.isInteger(raw.threadFailStreak) && raw.threadFailStreak >= 0 ? raw.threadFailStreak : 0, orphans: map(raw.orphans), stewards: map(raw.stewards), churn: map(raw.churn), failures: map(raw.failures), quiet: quietMap(raw.quiet), quietTries: triesMap(raw.quietTries) };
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
// Clock seam for the scan (WATCHDOG_NOW, epoch milliseconds, read at every scan). Unset or not a number means real time.
function watchdogNow(): number {
  const raw = watchdogSetting("WATCHDOG_NOW");
  const n = Number(raw);
  return raw !== "" && Number.isFinite(n) ? n : Date.now();
}
// Off only when the process env or the file says exactly 0: the two are read together, so setting either one is enough.
const watchdogCheckOff = (name: "STEWARD_WATCHDOG_THREADS" | "STEWARD_WATCHDOG_K8S" | "STEWARD_WATCHDOG_CHURN" | "STEWARD_WATCHDOG_QUIET" | "STEWARD_WATCHDOG_OPEN" | "STEWARD_WATCHDOG_LIVENESS" | "STEWARD_WATCHDOG_PLAN_REPEAT" | "STEWARD_WATCHDOG_READBACK"): boolean => (process.env[name] ?? "").trim() === "0" || (watchdogEnvFile()[name] ?? "").trim() === "0";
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
async function collectQuiet(now: number, dbPath: string, sqliteBin: string, ledgerBin: string, alerted: Alerted, found: Candidates, ownerWaits?: OwnerWaits): Promise<void> {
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

// The obl source (Trust 2.2a, L1 input): `obl open --json` through WATCHDOG_OBL_BIN. Not installed is "missing", which raises no alert. Installed and failing, timed out, unparsable, or without a list is a source error.
// L4 cap: an agent hold ends at most this long after its anchor (Trust 2.2a).
const HOLD_CAP_MS = 24 * 3_600_000;
// L2-L3: a liveness flag still open this long gets its one Main escalation.
const MAIN_ESCALATE_MS = 2 * 3_600_000;
// owner: thread refs of a ledger workstream (ledger rows only). An obl item never has owner refs, so owner activity can never mark it live.
type OblItem = { id: string; tasks: string[]; owner: string[]; holdUntil: number; parkedAt?: number; progress: number; waived: string; dependency: string };
// One obl item in the plan's format (PLAN-2.2.md §3). Only a named blocker and responsible party can set a hold deadline.
// state "waived" is an agent's waiver attempt (W1); waived is its refusal reason, empty otherwise.
function oblItem(raw: unknown, index: number): OblItem {
  const o = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const w = (o.waiting_on && typeof o.waiting_on === "object" ? o.waiting_on : {}) as Record<string, unknown>;
  const named = (v: unknown): boolean => typeof v === "string" && v.trim() !== "";
  const due = typeof o.next_check_by === "string" ? Date.parse(o.next_check_by) : NaN;
  const progress = Date.parse(String(o.last_progress_utc ?? ""));
  const state = typeof o.state === "string" ? o.state.trim().toLowerCase() : "";
  return {
    id: named(o.id) ? String(o.id) : `item-${index + 1}`,
    tasks: Array.isArray(o.tasks) ? o.tasks.filter(named).map(String) : [],
    owner: [],
    holdUntil: named(w.what) && named(w.who) ? due : NaN,
    progress,
    waived: state === "waived" ? (named(o.waiver_reason) ? String(o.waiver_reason) : "state waived with no reason given") : "",
    dependency: named(w.ref) ? String(w.ref).trim() : "",
  };
}
// Whether the owner authored a hold. This run cannot establish that: card answers are tamper-evident records, not authorship, and the shared GitHub account proves nothing. So it is false, and every agent hold ends within HOLD_CAP_MS.
function ownerAuthored(_item: OblItem): boolean {
  return false;
}
// The ledger source (Trust 2.2a, L1 input, #5864): `ledger list workstreams --json` through WATCHDOG_LEDGER_BIN. Absent is "missing", which raises no alert. Installed and failing, timed out, unparsable, or not a list is a source error.
// Each ledger workstream row becomes one item `ledger:<name>`. The real rows carry `status` (active, parked or done), `closed_at`, `parked_at`, `parked_why`, `unparked_at`, `pane` and `conversation`. `state` is free text and is never read. A done row, or one with closed_at, is not open.
// A parked row is a hold: it is quiet until 24 hours after parked_at (the hold cap), and only with a named blocker (parked_why) and owner thread. A row with no thread ref cannot be probed, so nothing can be working for it: it stays an item and is flagged, never dropped.
function ledgerItems(rows: unknown[]): OblItem[] {
  const str = (v: unknown): string => (typeof v === "string" ? v.trim() : "");
  const items: OblItem[] = [];
  rows.forEach((row, index) => {
    if (typeof row !== "object" || row === null) return;
    const w = row as Record<string, unknown>;
    if (str(w.closed_at) !== "" || str(w.status).toLowerCase() === "done") return;
    const parkedAt = Date.parse(str(w.parked_at));
    const park = str(w.status).toLowerCase() === "parked" && str(w.unparked_at) === "" && Number.isFinite(parkedAt);
    const owner = [w.pane, w.conversation].map(stripT3Prefix).filter((r) => r !== "");
    items.push({
      id: `ledger:${str(w.name) || `row-${index + 1}`}`,
      tasks: [],
      owner,
      holdUntil: park && str(w.parked_why) !== "" && owner.length > 0 ? parkedAt + HOLD_CAP_MS : NaN,
      parkedAt,
      progress: NaN,
      waived: "",
      dependency: "",
    });
  });
  return items;
}
// Resolve only references actually in use. An open dependency has a null close time.
// A missing record, unknown state or failed read is never evidence of closure.
async function dependencyTimes(items: OblItem[], p: ReturnType<typeof watchdogPaths>): Promise<Map<string, number | null>> {
  const refs = new Set(items.filter((i) => !i.waived && i.dependency).map((i) => i.dependency));
  const times = new Map<string, number | null>();
  if (!refs.size) return times;
  if ([...refs].some((ref) => ref.startsWith("ask:"))) {
    const bin = findOnPath(p.ledgerBin);
    if (bin) {
      try {
        const res = await runCommandResult(bin, ["list", "asks", "--json"], { timeout: LEDGER_TIMEOUT_MS, env: { ...process.env, PATH: checkPath() } });
        const rows = res.code === 0 && !res.timedOut ? JSON.parse(res.stdout) : null;
        if (Array.isArray(rows)) for (const row of rows) {
          const ref = `ask:${row?.id}`;
          if (!refs.has(ref)) continue;
          const at = Date.parse(row.closed_at || row.answered_at);
          if (row.state === "open") times.set(ref, null);
          else if (Number.isFinite(at)) times.set(ref, at);
        }
      } catch { /* Each unresolved reference gets its own dependency-read error below. */ }
    }
  }
  for (const ref of refs) {
    const [kind, id, gate] = ref.split(":");
    try {
      if (kind === "run" || kind === "gate") {
        const journal = JSON.parse(await runText(p.t3Bin, ["workflow", "show", id, "--json"], { timeout: LEDGER_TIMEOUT_MS }));
        if (journal?.run?.runId !== id) continue;
        const records = kind === "run" ? [journal.run] : journal.steps.filter((step: any) => step.kind === "ask" && step.name === gate);
        if (records.length !== 1) continue;
        const { status, endedAt } = records[0];
        if (["running", "waiting", "paused", "queued"].includes(status) && endedAt == null) times.set(ref, null);
        else if (Number.isFinite(Date.parse(endedAt))) times.set(ref, Date.parse(endedAt));
      } else if (kind === "pr") {
        const [repo, number] = id.split("#");
        const bin = findOnPath(p.sqliteBin);
        if (!bin || !/^\d+$/.test(number)) continue;
        // Use the same linked PR snapshots as quietSelect. The most recently updated copy wins.
        const [row] = await sqliteRows(bin, p.t3Db, `SELECT json_extract(pr.value,'$.snapshot') AS snapshot
          FROM orchestration_v2_projection_threads t, json_each(t.payload_json,'$.pullRequests') pr
          WHERE json_extract(pr.value,'$.repository')=${sqlQuote(repo)} COLLATE NOCASE
          AND json_extract(pr.value,'$.number')=${Number(number)}
          ORDER BY json_extract(pr.value,'$.snapshot.updatedAt') DESC LIMIT 1;`);
        const snapshot = JSON.parse(String(row?.snapshot));
        const ended = Date.parse(snapshot.mergedAt ?? snapshot.closedAt);
        if (snapshot.state === "open") times.set(ref, null);
        else if (["merged", "closed"].includes(snapshot.state) && Number.isFinite(ended)) times.set(ref, ended);
      }
    } catch { /* Leave the reference unresolved for the item's dependency-read error. */ }
  }
  return times;
}

async function ledgerWorkstreamsSource(ledgerBin: string): Promise<{ rows?: unknown[]; status: "missing" | "ok" | "error"; detail: string; items: OblItem[] }> {
  const bin = findOnPath(ledgerBin);
  if (!bin) return { status: "missing", detail: "", items: [] };
  const run = await runCommandResult(bin, ["list", "workstreams", "--json"], { timeout: LEDGER_TIMEOUT_MS, env: { ...process.env, PATH: checkPath() } });
  if (run.timedOut || run.code !== 0) return { status: "error", detail: "ledger list workstreams failed or timed out", items: [] };
  let parsed: unknown;
  try {
    parsed = JSON.parse(run.stdout);
  } catch {
    return { status: "error", detail: "ledger list workstreams output is not JSON", items: [] };
  }
  if (!Array.isArray(parsed)) return { status: "error", detail: "ledger list workstreams output is not a list", items: [] };
  return { status: "ok", detail: "", items: ledgerItems(parsed), rows: parsed };
}

async function oblOpenSource(oblBin: string): Promise<{ status: "missing" | "ok" | "error"; items: OblItem[]; detail: string }> {
  const bin = findOnPath(oblBin);
  if (!bin) return { status: "missing", items: [], detail: "" };
  const run = await runCommandResult(bin, ["open", "--json"], { timeout: LEDGER_TIMEOUT_MS, env: { ...process.env, PATH: checkPath() } });
  if (run.timedOut || run.code !== 0) return { status: "error", items: [], detail: "obl open failed or timed out" };
  let parsed: unknown;
  try {
    parsed = JSON.parse(run.stdout);
  } catch {
    return { status: "error", items: [], detail: "obl open output is not JSON" };
  }
  const list = Array.isArray(parsed) ? parsed : Array.isArray((parsed as { items?: unknown } | null)?.items) ? (parsed as { items: unknown[] }).items : null;
  if (list === null || (parsed as { ok?: unknown } | null)?.ok === false) return { status: "error", items: [], detail: "obl open output has no list, or says ok:false" };
  return { status: "ok", items: list.map(oblItem), detail: "" };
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

// L1 (Trust 2.2a). An obl item is live when one of its own tasks is: its agent-check rows reach back over the stall window, or `thread show` says it is busy. The owner thread never counts for an obl item (that is how the December 13 idle children were missed). A valid hold not yet due is quiet.
// Returns the items still open, the ones new or changed since the last alert (alerted.liveness keeps item -> evidence, so an unchanged flag raises no second notice), and the items cleared since.
// A failed thread read is a named error, and that item is neither flagged nor cleared on it.
// `covers` says whether a flag belongs to a source this pass read. Only those flags can be cleared by it, so a pass over the ledger never clears an obl flag (and the other way round).
// `askRefs` (L6) are the threads an open ask points at: an item waiting on its owner is not stalled.
// The flags a late row can prove wrong (Trust 2.2a): an activity-based stall, not a waiver or a closed dependency.
const STALL_FLAG_KINDS = new Set(["missing-handoff", "hold-expired"]);
const evidenceHash = (evidence: string): string => createHash("sha256").update(evidence).digest("hex").slice(0, 16);
// `dest` is the configured Coordinator thread (readThreadId), the destination a flag's notice is keyed to.
async function oblLiveness(items: OblItem[], p: ReturnType<typeof watchdogPaths>, now: number, alerted: Alerted, covers: (id: string) => boolean = () => true, askRefs: Set<string> = new Set(), dest = ""): Promise<{ open: string[]; fresh: string[]; cleared: string[]; errors: string[]; waived: { id: string; reason: string }[]; early: string[] }> {
  const since = now - stallMinutes() * 60_000;
  const stallMs = stallMinutes() * 60_000;
  // An item's probes: its own tasks, and for a ledger row its owner threads. Owner refs are never set on an obl item.
  const probes = (i: OblItem): string[] => [...i.tasks, ...i.owner];
  // Trust 2.2a liveness false alert: each stall flag still saved (open now, or cleared by this pass), with its tasks and alert time. The tasks come from the saved flag (`<kind>|<tasks>|coordinator`), read before this pass rewrites it.
  const episodes = Object.keys(alerted.liveSince)
    .map((id) => {
      const parts = (alerted.liveness[id] ?? "").split("|");
      return { id, kind: parts[0] ?? "", tasks: (parts[1] ?? "").split(",").filter((t) => t !== ""), at: Date.parse(alerted.liveSince[id]) };
    })
    .filter((e) => STALL_FLAG_KINDS.has(e.kind) && e.tasks.length > 0 && Number.isFinite(e.at));
  const episodeTasks = new Map<string, { id: string; at: number }[]>();
  for (const e of episodes) for (const t of e.tasks) episodeTasks.set(t, [...(episodeTasks.get(t) ?? []), { id: e.id, at: e.at }]);
  const wanted = new Set([...items.flatMap(probes), ...episodeTasks.keys()]);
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
  const waived: { id: string; reason: string }[] = [];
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
  const deps = await dependencyTimes(items, p);
  // Only an observed end releases the anchor. An edit or an unreadable source cannot renew a hold.
  const holds = new Set(items.filter((i) => Number.isFinite(i.holdUntil)).map((i) => i.id));
  for (const id of Object.keys(alerted.holdAnchor)) if (covers(id) && !holds.has(id)) delete alerted.holdAnchor[id];
  for (const item of items) {
    let holdEnd = item.holdUntil;
    if (Number.isFinite(holdEnd) && !ownerAuthored(item)) {
      // Older records stored an evidence hash before the timestamp. Only the item identifies the hold.
      const saved = Number(String(alerted.holdAnchor[item.id]).split("|").pop());
      const anchor = Math.min(Number.isFinite(saved) ? saved : now, item.parkedAt ?? now, now);
      alerted.holdAnchor[item.id] = String(anchor);
      holdEnd = Math.min(holdEnd, anchor + HOLD_CAP_MS);
    }
    // W1: an agent's waiver attempt is refused. The item stays open on every scan, and no acknowledgement, missing blocker or owner, or deadline clears it.
    if (item.waived) {
      waived.push({ id: item.id, reason: item.waived });
      flag(item.id, `waiver-refused|${probes(item).join(",")}`);
      continue;
    }
    // A closed wait overrides its deadline until the item or one of its own tasks makes progress.
    if (item.dependency) {
      const closedAt = deps.get(item.dependency);
      if (closedAt === undefined) {
        errors.push(`dependency-read ${item.id}: cannot resolve ${item.dependency} locally`);
        unknown.add(item.id);
        continue;
      }
      if (closedAt !== null && !(item.progress > closedAt) && !probes(item).some((task) => (lastLog.get(task) ?? -Infinity) > closedAt)) {
        flag(item.id, `cleared-dependency|${probes(item).join(",")}|${item.dependency}|${closedAt}`);
        continue;
      }
    }
    if (Number.isFinite(holdEnd) && holdEnd > now) continue;
    const holdPassed = Number.isFinite(holdEnd); // the hold's end has passed: flagged as hold-expired
    let live = probes(item).some((task) => (lastLog.get(task) ?? -Infinity) >= since);
    let readFailed = false;
    for (const task of probes(item)) {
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
    if (probes(item).some((task) => matchesOwnerWaitRef(task, askRefs))) continue;
    flag(item.id, `${holdPassed ? "hold-expired" : "missing-handoff"}|${probes(item).join(",")}`);
  }
  const cleared: string[] = [];
  for (const id of Object.keys(alerted.liveness)) {
    if (open.includes(id) || unknown.has(id) || !covers(id)) continue;
    delete alerted.liveness[id];
    cleared.push(id);
  }
  return { open, fresh, cleared, errors, waived, early: [...early] };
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
  const p = watchdogPaths();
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
  const p = watchdogPaths();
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
async function scanCandidates(now: number): Promise<Candidates> {
  scanActive = true;
  try {
    return await scanCandidatesBody(now);
  } finally {
    scanActive = false;
  }
}

async function scanCandidatesBody(now: number): Promise<Candidates> {
  const p = watchdogPaths();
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
  // 0a. obl open and ledger workstreams (Trust 2.2a, L1, #5864). An open item with no live probe of its own is flagged missing-handoff. Only a new or changed flag counts (see oblLiveness), so an unchanged flag raises no second notice.
  // A missing source is quiet; an installed source that fails is a named source error. The two sources share one liveness pass, so a flag of one source is never cleared by a scan of the other.
  if (livenessOn && gates) {
    const obl = await oblOpenSource(p.oblBin);
    const ledgerSrc = await ledgerWorkstreamsSource(p.ledgerBin);
    ownerWaits = await ledgerOpenOwnerRefs(p.ledgerBin, ledgerSrc);
    if (obl.status === "ok") found.livenessSources += 1;
    if (ledgerSrc.status === "ok") found.livenessSources += 1;
    found.sourceStatus = `obl=${obl.status} ledger=${ledgerSrc.status}`;
    if (obl.status === "error") {
      found.sourceErrors += 1;
      found.details.push(`source-error obl: ${obl.detail}`);
    }
    if (ledgerSrc.status === "error") {
      found.sourceErrors += 1;
      found.details.push(`source-error ledger: ${ledgerSrc.detail}`);
    }
    // The pass runs only when neither installed source failed: a pass over a partial list would clear the flags of the failed one.
    if (obl.status !== "error" && ledgerSrc.status !== "error" && (obl.status === "ok" || ledgerSrc.status === "ok")) {
      const items = [...(obl.status === "ok" ? obl.items : []), ...(ledgerSrc.status === "ok" ? ledgerSrc.items : [])];
      found.livenessItems += items.length;
      try {
        const covers = (id: string): boolean => (id.startsWith("ledger:") ? ledgerSrc.status === "ok" : obl.status === "ok");
        // L6: the threads an open ask points at (a failed ask read adds nothing, so the scan still reads the rest). Dependency checks use the original wait references.
        const asksRead = ownerWaits;
        if (asksRead.failed) {
          found.sourceErrors += 1;
          found.details.push("source-error ledger-asks: the open asks or workstreams could not be read; the wait check ran without them");
        }
        // L6: an item whose thread waits on an open gate's owner is waiting on the owner, not stalled. The gate's ownerThread joins the open asks.
        const askRefs = new Set<string>([...asksRead.refs, ...gates.owners]);
        // The Coordinator thread the notice goes to: the configured id keys the saved flag, and the delivery record names where the text landed.
        const coordinatorNow = readThreadId().threadId;
        const live = await oblLiveness(items, p, now, alerted, covers, askRefs, coordinatorNow);
        liveStanding = live.open; // Only escalate flags this scan could verify.
        found.livenessFlagged = live.fresh.length;
        found.waiverRefused = live.waived.length;
        found.waiverNew = live.fresh.filter((id) => (alerted.liveness[id] ?? "").split("|")[0] === "waiver-refused").length;
        const waivedWhy = new Map(live.waived.map((w) => [w.id, w.reason] as const));
        const freshWhy = new Map<string, string>();
        for (const id of live.fresh) {
          const kind = (alerted.liveness[id] ?? "").split("|")[0];
          const why = kind === "waiver-refused" ? `a waiver attempt is refused: ${waivedWhy.get(id) ?? "no reason given"}` : kind === "hold-expired" ? "its hold deadline has passed" : kind === "cleared-dependency" ? "the dependency closed without follow-through" : `no task or owner thread of its own is working or has logged in the last ${stallMinutes()} minutes`;
          freshWhy.set(id, why);
          if (kind === "waiver-refused") continue; // logged per scan below, with its reason
          found.details.push(`liveness ${kind} ${id}: ${why}`);
          appendWorkflowLog("watchdog-liveness", kind, id, { action: "watchdog-liveness", item: id, reason: why, detectMinutes: stallMinutes(), scanUtc: new Date(now).toISOString() });
        }
        // A refused waiver is reported on every scan it stands, so the scan result and the log both name the item and the reason.
        for (const w of live.waived) {
          found.details.push(`waiver-refused ${w.id}: ${w.reason}`);
          appendWorkflowLog("watchdog-liveness", "waiver-refused", w.id, { action: "watchdog-liveness", item: w.id, reason: w.reason });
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
        // One Coordinator notice per scan for the new or changed flags, each named with its reason. Each was marked when attempted (oblLiveness), so an unchanged tick sends nothing.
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
  else found.threadsInfo = await scanThreads(p.t3Db, p.sqliteBin, alerted, found).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 9. the four Kubernetes Discord stewards
  if (watchdogCheckOff("STEWARD_WATCHDOG_K8S")) found.stewardsInfo = "off";
  else found.stewardsInfo = await scanStewards(p.opBin, p.kubectlBin, alerted, found, now).catch((err) => `failed: ${String((err as Error).message ?? err).split("\n")[0]}`);

  // 10. quiet threads (model-free: the judge step asks the model about the new ones)
  await collectQuiet(now, p.t3Db, p.sqliteBin, p.ledgerBin, alerted, found, ownerWaits).catch((err) => {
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
async function scanThreadsProof(proof: { t3Db: string; alertedPath: string }, now: number = watchdogNow()): Promise<Candidates> {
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
    const { triageBin } = watchdogPaths();
    const { notifyFailures: _notifyFailures, threadCheckStreak: _threadCheckStreak, threadsInfo: _threadsInfo, stewardsInfo: _stewardsInfo, churnTargets: _churnTargets, churnInfo: _churnInfo, quietInfo: _quietInfo, quietThreads: _quietThreads, quietToJudge: _quietToJudge, quietItems: _quietItems, quietLeft: _quietLeft, planRepeatFlagged: _planRepeatFlagged, planRepeatNew: _planRepeatNew, sourceErrors: _sourceErrors, livenessFlagged: _livenessFlagged, waiverRefused: _waiverRefused, waiverNew: _waiverNew, readbackFailures: _readbackFailures, cardReadbackFailures: _cardReadbackFailures, cardNoticeFailures: _cardNoticeFailures, livenessSources: _livenessSources, livenessItems: _livenessItems, sourceStatus: _sourceStatus, ...forTriage } = c; // the triage helper takes the counts it knows and nothing else (the readiness lines and the standing churn count are for the scan row)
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
          // Hard signals (Trust 2.2a): optional, so a run journaled before them still replays. Any nonzero blocks the info-logged downgrade.
          planRepeatFlagged: Schema.optionalKey(Schema.Number),
          planRepeatNew: Schema.optionalKey(Schema.Number),
          sourceErrors: Schema.optionalKey(Schema.Number),
          livenessSources: Schema.optionalKey(Schema.Number),
          sourceStatus: Schema.optionalKey(Schema.String),
          livenessItems: Schema.optionalKey(Schema.Number),
          livenessFlagged: Schema.optionalKey(Schema.Number),
          waiverRefused: Schema.optionalKey(Schema.Number),
          waiverNew: Schema.optionalKey(Schema.Number),
          readbackFailures: Schema.optionalKey(Schema.Number),
          // Added with the delivery records: the card's own notice failures, and the notices cut to the cap. Optional, so a run journaled before them still replays.
          cardReadbackFailures: Schema.optionalKey(Schema.Number),
          cardNoticeFailures: Schema.optionalKey(Schema.Number),
          noticeCut: Schema.optionalKey(Schema.Number),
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
        const found = yield* Effect.promise(() => scanCandidates(watchdogNow()));
        const candidateCount = candidateCountOf(found);
        // The hard-signal and standing counts. The same values go on the scan row and in the return, so the two cannot drift.
        const measures = {
          planRepeatFlagged: found.planRepeatFlagged,
          planRepeatNew: found.planRepeatNew,
          sourceErrors: found.sourceErrors,
          livenessSources: found.livenessSources,
          livenessItems: found.livenessItems,
          sourceStatus: found.sourceStatus,
          livenessFlagged: found.livenessFlagged,
          waiverRefused: found.waiverRefused,
          waiverNew: found.waiverNew,
          readbackFailures: found.readbackFailures,
          cardReadbackFailures: found.cardReadbackFailures,
          cardNoticeFailures: found.cardNoticeFailures,
          noticeCut: scanNoticeCuts,
        };
        // Logged here, inside the scan, so a run that later pauses or waits on a question has still left its record. With no candidates the row never says quiet after a failure:
        // a failed read-back gives receipt-unconfirmed (it wins when both counts are set, as in the return below), and a failed send gives notice-unsent. Both totals stay on the row.
        const quietOutcome = found.readbackFailures > 0 ? "receipt-unconfirmed" : found.notifyFailures > 0 ? "notice-unsent" : "quiet";
        appendWorkflowLog("watchdog-hourly", candidateCount > 0 ? "candidates" : quietOutcome, found.details.join("; "), {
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
          ...measures,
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
          ...measures,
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
            judgeQuiet(watchdogNow(), quietItems.map((i) => ({ threadId: i.threadId, msgId: i.msgId, step: i.step, quietMinutes: i.quietMinutes })), {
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
            processOpenItems(watchdogNow(), {
              runCmd: runIntentCommand,
              sendToThread: (threadId: string, message: string) => deliverNotice("open-items", threadId, message),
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

    // Only a card's own read-back failed (it is not a candidate, so it opens no card about itself). That is still no healthy tick: the row says so, and nothing is triaged or carded.
    // The outcome does not end in "-failed", so the watchdog does not count its own row as a workflow failure.
    if (check.candidateCount === 0 && (check.readbackFailures ?? 0) > 0) {
      yield* step(
        "log-receipt-unconfirmed",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "receipt-unconfirmed", `card notice not read back: ${check.cardReadbackFailures ?? 0}`, {
            action: "watchdog-readback",
            readbackFailures: check.readbackFailures,
            cardReadbackFailures: check.cardReadbackFailures ?? 0,
          });
          return { ok: true };
        }),
      );
      return { outcome: "receipt-unconfirmed", errorsLastHour: check.errorsLastHour, candidateCount: 0, triage: "skipped" };
    }

    // A failed send with no other candidate (the Main escalation, say) is logged and returned as notice-unsent, never healthy. No card, no triage, no model call: nothing is carded for a send that failed.
    // The outcome does not end in "-failed", so no run-end notice is sent and the failure is not re-counted on the next scan.
    if (check.candidateCount === 0 && (check.notifyFailures ?? 0) > 0) {
      yield* step(
        "log-notice-unsent",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "notice-unsent", `notices not sent: ${check.notifyFailures}`, { action: "watchdog-delivery", notifyFailures: check.notifyFailures });
          return { ok: true };
        }),
      );
      return { outcome: "notice-unsent", errorsLastHour: check.errorsLastHour, candidateCount: 0, triage: "skipped" };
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
      // The hard-signal counts come from the scan step's own return (Trust 2.2a); spelled out so the Candidates type is complete.
      planRepeatFlagged: check.planRepeatFlagged ?? 0,
      planRepeatNew: check.planRepeatNew ?? 0,
      sourceErrors: check.sourceErrors ?? 0,
      livenessSources: check.livenessSources ?? 0,
      livenessItems: check.livenessItems ?? 0,
      livenessFlagged: check.livenessFlagged ?? 0,
      waiverRefused: check.waiverRefused ?? 0,
      waiverNew: check.waiverNew ?? 0,
      readbackFailures: check.readbackFailures ?? 0,
      cardReadbackFailures: check.cardReadbackFailures ?? 0,
      cardNoticeFailures: check.cardNoticeFailures ?? 0,
      sourceStatus: check.sourceStatus ?? "obl=not-read ledger=not-read",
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
    // The guards are the candidate counts (candidateCountOf), so a standing flag that is not new can be logged as an info stop; the standing counts go on the row below.
    if (triage.ok && triage.severity === "info" && triage.action === "ack" && check.notifyFailures === 0 && (check.churnAlerts ?? 0) === 0 && (check.planRepeatNew ?? 0) === 0 && (check.sourceErrors ?? 0) === 0 && (check.livenessFlagged ?? 0) === 0 && (check.waiverNew ?? 0) === 0 && (check.readbackFailures ?? 0) === 0) {
      yield* step(
        "log-info-stop",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "info-logged", `${triage.summary} | ${deterministic}`, {
            candidateCount: check.candidateCount,
            workflowFailures: check.workflowFailures,
            crashedRuns: check.crashedRuns,
            notifyFailures: check.notifyFailures,
            planRepeatFlagged: check.planRepeatFlagged,
            waiverRefused: check.waiverRefused,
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
    // The Coordinator notice for this card goes through deliverNotice, the one notice path (Trust 2.2a, row A3). The card itself opens with notify: false, so there is one send and no second notice.
    // The notice holds the literal "watchdog-alert" and the full title. If it fails, the card title says NOT NOTIFIED, as the card did before.
    const coordinatorId = readThreadId().threadId;
    // Its own step, so a resumed run (the card below pauses it) does not send the notice again. The result is journaled as { ok }.
    const cardNotice = yield* step(
      "notify-coordinator-card",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        const sent = yield* Effect.promise(() => deliverNotice("watchdog-alert", coordinatorId, `"watchdog-alert" card: ${title}`));
        return { ok: sent.ok === true };
      }),
    );
    const cardNotified = cardNotice.ok;
    const choiceOpt = yield* watchdogHelpers.askOwner(
      "watchdog-alert",
      {
        title: ((cardNotified ? "" : "NOT NOTIFIED: ") + title).slice(0, 280),
        notify: false,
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
