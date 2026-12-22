// Native T3 stewards and link renewal. The watchdog registers separately.
// The scout model comes from ~/.config/agent-harness/seat-models.json. Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml inside a journaled step (one-line kill switch).
// An entry may add `hosts: [name, ...]`: it then runs only on a machine whose hostname (STEWARD_HOSTNAME overrides it) is listed; without `hosts:` it runs on any personal host.
// An entry runs only when it also names who approved it and when (`approved_by`, `approved_at: YYYY-MM-DD`); the watchdog alerts on an enabled entry that does not.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { createHash } from "node:crypto";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, readThreadId, sendToThread } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import type { OwnerCtx } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { scheduleApproval, scheduleApprovalNow, approvalSkipDetail, stewardHostname } from "../../.local/share/agent-harness/workflow_clients/schedule-approval.ts";
import { LOG_PATH, DAY_MS, DAILY_SLACK_MS, appendWorkflowLog, checkPath, runCommandResult, lastLineOf, readLines, rowTime } from "../../.local/share/agent-harness/workflow_clients/scheduled-runtime.ts";
import { deliverNotice, readJsonlRows } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
export { scheduleApproval };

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

export function isScheduleEnabledInText(raw: string, name: string, hostname?: string): boolean {
  return scheduleApproval(raw, name, hostname).ok;
}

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

// What the stewards need from the desktop. `steward-inputs-push` there fills ~/omarchy-state/ on this host once a day at about 08:00 UTC and sends a receipt last. Nothing else writes those files, so the receipt says how
// old each copy is; a file's own time says only when the desktop last changed it, which can be days ago in a good copy.
const DESKTOP_USAGE = ["token-efficiency/usage.sqlite", "token-efficiency/log.jsonl"];
const DESKTOP_SESSION_COST = "`session-cost --db ~/omarchy-state/token-efficiency/usage.sqlite`"; // without --db it reads this host's own database, which has only the sessions that ran here
const STALE_HOURS = 36; // the copy runs every 24 hours: at 36 one was missed
function desktopPath(name: string): string {
  return path.join(os.homedir(), "omarchy-state", name);
}
function ageReason(time: unknown, now: number): string {
  const hours = (now - Date.parse(String(time))) / 3_600_000;
  if (Number.isNaN(hours)) return "no time recorded";
  return hours < 0 ? "its time is in the future" : hours >= STALE_HOURS ? `${Math.floor(hours)} hours` : "";
}
// Why a copy is old, from its receipt row {copied, newest_request?}; "" when it is not. Old data in a new copy (`newest_request`, the usage database only) is old too.
export function staleReason(row: any, now: number): string {
  const copy = ageReason(row?.copied, now);
  if (copy || row.newest_request === undefined) return copy;
  const data = ageReason(row.newest_request, now);
  return data && `newest request: ${data}`;
}
// Why an input cannot be used; "" when it can. A name with an extension is a file, any other a folder; the wrong kind of thing at that path fails to open or to list.
function missingReason(name: string): string {
  try {
    if (!path.extname(name)) return fs.readdirSync(desktopPath(name)).length ? "" : "empty";
    const fd = fs.openSync(desktopPath(name), "r");
    try {
      return fs.readSync(fd, Buffer.alloc(1), 0, 1, 0) ? "" : "empty";
    } finally {
      fs.closeSync(fd);
    }
  } catch (err) {
    return String((err as { code?: string }).code ?? err);
  }
}
// One line per bad input: `inputs missing: <path>` (with the reason, when something is there) or `inputs stale (<age>): <path>`.
export function inputProblems(names: string[], now: number): { missing: string[]; stale: string[] } {
  let receipt: any;
  try {
    receipt = JSON.parse(fs.readFileSync(desktopPath("steward-inputs-receipt.json"), "utf8"));
  } catch {
    // no receipt, or not JSON: every input below has no time recorded
  }
  const missing: string[] = [];
  const stale: string[] = [];
  for (const name of names) {
    const why = missingReason(name);
    const age = why ? "" : staleReason(receipt?.items?.[name], now);
    if (why) missing.push(`inputs missing: ~/omarchy-state/${name}${why === "ENOENT" ? "" : ` (${why})`}`);
    if (age) stale.push(`inputs stale (${age}): ~/omarchy-state/${name}`);
  }
  return { missing, stale };
}
// The PRs that `review-intent` was run on since `since` and did not clear, from the rows of its log: the last run of a PR decides, and only exit 0 is a check. `card` is short and names each PR; `reasons` has the whole
// reason of each. Both are "" when every PR was checked. A row that names no PR (a run on an intent file) is not a check of one.
export function uncheckedPrs(rows: Record<string, unknown>[], since: number): { card: string; reasons: string } {
  const last = new Map<string, Record<string, unknown>>();
  for (const row of rows) {
    const pr = String(row.pr ?? "").split("/").pop();
    if (pr && Date.parse(String(row.ts)) >= Math.floor(since / 1000) * 1000) last.set(pr, row); // the log's times are whole seconds
  }
  if (last.size === 0) return { card: "No PR was checked: review-intent logged no run for one.", reasons: "" };
  const bad = [...last].filter(([, row]) => row.exit !== 0);
  if (bad.length === 0) return { card: "", reasons: "" };
  return { card: `Not checked: ${bad.map(([pr]) => pr).join(", ")} (${bad.length} of ${last.size} PRs).`, reasons: bad.map(([pr, row]) => `${pr}: exit ${row.exit}, ${row.reason}`).join("\n") };
}

interface StewardSpec {
  name: string;
  // The key in steward-threads.json. Schedules of one family share it (one durable thread), so they must fire at different times; a schedule that can fire alongside another gets its own.
  threadKey: string;
  trigger: unknown;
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
  // The desktop's files this steward needs, as paths in ~/omarchy-state/. Checked before the model starts. A problem is logged (`inputs-missing`, `inputs-stale`), told to the model, and put at the top
  // of the report by this file, so an all-clear cannot hide it. The model still runs: it has other sources.
  inputs?: string[];
  // The task runs `review-intent` on PRs. An all-clear is replaced by the list of the PRs that were not checked.
  checksPrs?: boolean;
  // One line about where the numbers come from, put at the top of the report by this file whatever the model says.
  source?: string;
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
    timeout: "30 minutes",
    project: SCRATCH_PROJECT,
    // The `burn-daily` run (burn-check.ts --always) wakes the steward with the reading every morning. The reading is added to the brief when it can be had; without it the steward still runs from session-cost.
    precheck: { kind: "steward-check", script: "burn-check.ts", args: ["--always"], schedule: "burn-daily", optional: true, timeoutMs: 300_000 },
    inputs: DESKTOP_USAGE,
    task:
      "Audit Claude and model token use and the weekly limit burn rate. Run " + DESKTOP_SESSION_COST + " (list-price $/day per seat, last 7 days against the 7 before) and read ~/omarchy-state/token-efficiency/log.jsonl: both are the desktop's, copied here once a day. " +
      "Read what is there: never run `session-cost --refresh` or the token-efficiency collect.py (agents are refused them, and they load the host). If the `Data collected:` time in the `session-cost` output is old, or it prints a line that starts with `STALE:`, say how old in your report and report from the data there is. " +
      "If you start any background command anyway, wait for it in this same turn: note its process id, then run `timeout 550 tail --pid=<pid> -f /dev/null` again and again, each call with a tool timeout of 600000 ms. When a wait ends with exit status 124, the 550 seconds ran out and the process is still running, so wait again; when it ends with exit status 0, the process has ended. You must not end your turn, and must not say you will report later, while a process runs: your reply is the result. " +
      "Report only a seat or model whose spend jumped against the prior window, a cache-read or cache-write ratio that fell, or a weekly-limit burn rate that would use the limit up before the week ends, with the numbers and the seat. " +
      "Read-only: change nothing. Reply HEALTHY if the burn rate is on track and nothing jumped.",
  },
  {
    name: "steward-token-burn-rate",
    // Its own thread: it fires every 30 minutes, including at 08:00 beside steward-token-efficiency, and one thread must never get two turns at once.
    threadKey: "steward-token-burn-rate",
    trigger: every("30 minutes"),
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
    project: SCRATCH_PROJECT,
    inputs: ["workflows", "agent-check", "vouch", "decision-cli", "plane-sync"].map((name) => `agent-ops/${name}.jsonl`),
    task:
      "Daily retro of today's agent work: find recurring mistakes and friction (the same correction twice, repeated review findings, failed or stalled runs) " +
      "from ~/.local/state/agent-ops/*.jsonl (this machine), ~/omarchy-state/agent-ops/*.jsonl (the desktop, copied once a day at about 08:00 UTC) and today's session records, and from the retro repo ~/git/retro when it has anything newer (its entry point is ~/git/retro/src/retro-cli/main.ts). Read-only: change nothing. Name each pattern with evidence and a suggested fix; otherwise reply NONE.",
    mondayTask:
      "It is Monday: also do the weekly retro over the last 7 days, and say which patterns repeat across days, not only today's. The latest weekly mistakes report URL is in the `steward-retro-mistakes-report` row of ~/.local/state/agent-ops/workflows.jsonl (its detail): read that page too.",
  },
  {
    name: "steward-retro-mistakes-report",
    threadKey: "steward-retro-mistakes-report",
    trigger: daily("07:30"),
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
    weekday: 1,
    seat: "lead",
    timeout: "20 minutes",
    project: SCRATCH_PROJECT,
    inputs: DESKTOP_USAGE,
    source: "These numbers come from `session-cost` on the desktop's usage data, not from the audit scripts.",
    task:
      "Weekly token audit (Mondays): post a one-page before/after of token use on shartifacts; put the page link in your reply. \"After\" is the 7 days ending now; \"before\" is the 7 days before that. " +
      "Use " + DESKTOP_SESSION_COST + ", which prints both windows side by side from the desktop's usage data, copied here once a day. Never run `session-cost --refresh`. " +
      "Do not run the audit-1116 scripts in ~/.local/share/steward-checks/audit-1116/: they read the desktop's transcripts and T3 database, which are not copied here, so on this machine they would leave out most of the use. " +
      `Say so in the first line of the page, with the \`Data collected:\` time that \`session-cost\` prints. If it prints a line that starts with \`STALE:\`, copy that line to the page and your reply. ${PUBLISH_PAGE_RULE}`,
  },
  {
    name: "steward-retro-intent-replay",
    threadKey: "steward-retro-lead",
    trigger: daily("08:00"),
    weekday: 1,
    seat: "lead",
    timeout: "60 minutes",
    project: SCRATCH_PROJECT,
    inputs: ["coordinator/intents", "agent-ops/change-records", "agent-traces/emitted/review", "agent-ops/workflows.jsonl"],
    checksPrs: true,
    task:
      "Weekly intent replay (Mondays): pick up to 10 PRs merged in the last 7 days that cite asks or touch leads, briefs or permissions. " +
      "For each, generate the Owner intent block with `XDG_STATE_HOME=~/omarchy-state AGENT_TRACES_DIR=~/omarchy-state/agent-traces review-intent --pr OWNER/REPO#N` and run one fresh Opus reviewer on its merged head against that block. " +
      "The two variables are for that command only: they make it read the desktop's approved intents and records, and log where this run looks for your checks. On the personal profile `review-intent` verifies the `land` record cited by the PR's `Intent:` line, or reads the legacy change record for the merged head if that line is absent. On exit 2, skip the PR and list it as unreviewable with the reason. " +
      "Publish one page of the departures on shartifacts, each with its PR link, and put the page link in your reply. " +
      `${PUBLISH_PAGE_RULE} Reply NONE, and publish no page, only if \`review-intent\` exited 0 for every PR and none departs from its intent. Otherwise never reply NONE: list the PRs that were not checked, with their reasons, in your reply.`,
  },
  {
    name: "steward-obligations",
    threadKey: "steward-obligations",
    trigger: daily("04:00"),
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
    project: SCRATCH_PROJECT,
    task:
      "Daily board hygiene on GitHub and Plane: stale PRs and issues, items with no owner or no next step, and drift between a PR and its issue. Before you list a GitHub issue, or a Plane item that mirrors one, read the issue's GitHub label names; if it is labelled parked, do not list it until the label is removed. " +
      `Read-only: change nothing. List each item with its link. ${REPLY_RULE}`,
  },
  {
    name: "steward-board-gaps",
    threadKey: "steward-board-grooming",
    trigger: daily("07:20"),
    minDaysSinceLastRun: 3,
    project: SCRATCH_PROJECT,
    task:
      "Review gaps, every third day: find work that is done (a merged PR or a closed Plane item) but has no review and no follow-up ask recorded, and say for each whether a review is needed or why none is. " +
      `${SCOUT_RULE} List each item with its link. ${REPLY_RULE}`,
  },
];

// ---- model-free prechecks ----

interface PrecheckResult {
  status: "wake" | "quiet" | "failed" | "unavailable";
  text: string;
  detail: string;
  // The id the check was given as its `run.id` (0 when the precheck has no check input); the steward's log rows for this run repeat it as `run_id`.
  runId: number;
}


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
          if (!approval.ok) appendWorkflowLog(spec.name, "skipped-disabled", approvalSkipDetail(approval.reason, stewardHostname()));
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

      let inputProblem = "";
      let startedAtMs = 0;
      if (spec.inputs) {
        const names = spec.inputs;
        const checked = yield* step(
          "check-inputs",
          { returns: Schema.Struct({ problems: Schema.String, atMs: Schema.Number }) },
          Effect.gen(function* () {
            const atMs = Date.now();
            const withRun = { run_id: atMs, ...runExtra };
            const { missing, stale } = inputProblems(names, atMs);
            if (missing.length) appendWorkflowLog(spec.name, "inputs-missing", missing.join("; "), withRun, 2000);
            if (stale.length) appendWorkflowLog(spec.name, "inputs-stale", stale.join("; "), withRun, 2000);
            return { problems: [...missing, ...stale].join("\n"), atMs };
          }),
        );
        inputProblem = checked.problems;
        startedAtMs = checked.atMs;
        runExtra = { run_id: checked.atMs, ...runExtra }; // a steward with no precheck has no run id yet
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
      const brief = `Seat: ${seatTitle} — ${loaded.label}\n${spec.task}${loaded.monday && spec.mondayTask ? ` ${spec.mondayTask}` : ""}\n\n${reportLine}${inputProblem ? `\n\nInput check, done before you started. These lines are put at the top of your report for you; report from what there is:\n${inputProblem}` : ""}${checkText ? `\n\nCheck output:\n${checkText}` : ""}`;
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

      const said = String(res?.value ?? "").trim();
      const allClear = isHealthyReply(said);
      let unchecked = "";
      if (spec.checksPrs && allClear) {
        const prs = yield* step(
          "check-unchecked-prs",
          { returns: Schema.Struct({ card: Schema.String }) },
          Effect.gen(function* () {
            let rows: Record<string, unknown>[] = [];
            try {
              rows = readJsonlRows(desktopPath("review-intent/log.jsonl"));
            } catch {
              // no log: no PR was checked
            }
            const { card, reasons } = uncheckedPrs(rows, startedAtMs);
            if (card) appendWorkflowLog(spec.name, "prs-unchecked", reasons || card, runExtra, 20_000);
            return { card: reasons ? `${card} Reasons: the prs-unchecked row of run_id ${runExtra.run_id} in ~/.local/state/agent-ops/workflows.jsonl.` : card };
          }),
        );
        unchecked = prs.card;
      }
      // What this file found comes first; an all-clear below it would contradict it.
      const found = [unchecked, inputProblem].filter(Boolean).join("\n");
      const reply = [found, spec.source, found && allClear ? "" : said].filter(Boolean).join("\n");
      const needsAttention = found.length > 0 || !allClear;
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
          appendWorkflowLog(spec.name, "flagged", reply, { ...runExtra, ...(!allClear && startsWithAllClear(said) ? { healthyPrefix: true } : {}) });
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
          title: `${spec.name}: ${reply.slice(0, Math.max(unchecked.length, 140 + (spec.source?.length ?? 0)))}`,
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
        if (!approval.ok) appendWorkflowLog(name, "skipped-disabled", approvalSkipDetail(approval.reason, stewardHostname()));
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
