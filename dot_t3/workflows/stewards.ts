// Native T3 stewards and link renewal. The watchdog registers separately.
// The scout model comes from ~/.config/agent-harness/seat-models.json. Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml inside a journaled step (one-line kill switch).
// An entry may add `hosts: [name, ...]`: it then runs only on a machine whose hostname (STEWARD_HOSTNAME overrides it) is listed; without `hosts:` it runs on any personal host.
// An entry runs only when it also names who approved it and when (`approved_by`, `approved_at: YYYY-MM-DD`); the watchdog alerts on an enabled entry that does not.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { createHash } from "node:crypto";
import { harnessOfInstance, isLeadJob, loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, readThreadId, sendToThread, setThreadModel } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import type { OwnerCtx } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { scheduleApproval, scheduleApprovalNow, approvalsPath, approvalSkipDetail, stewardHostname } from "../../.local/share/agent-harness/workflow_clients/schedule-approval.ts";
import { LOG_PATH, DAY_MS, DAILY_SLACK_MS, appendWorkflowLog, checkPath, runCommandResult, lastLineOf, readLines, rowTime } from "../../.local/share/agent-harness/workflow_clients/scheduled-runtime.ts";
import { computersBrief, computersReport, helperBrief, linkedComputers, readingOf } from "../../.local/share/agent-harness/workflow_clients/look-back.ts";
import type { HelperResult, LinkedComputer, Reading } from "../../.local/share/agent-harness/workflow_clients/look-back.ts";
import { deliverNotice } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
export { scheduleApproval };

const { workflow, step, agent, daily, every } = T3;
const appendRealLog = appendWorkflowLog;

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
// The ends worth telling the Coordinator: a failure the watchdog counts, an audit that never settled, an unanswered flag, a damaged threads file. A routine end (skipped, quiet, healthy, link-renewed, info-logged) sends nothing.
function isNoticeOutcome(outcome: string): boolean {
  return outcome.endsWith("-failed") || outcome === "failed" || outcome === "incomplete" || outcome === "flag-timeout" || outcome === "threads-file-corrupt";
}

export function isScheduleEnabledInText(raw: string, name: string, hostname?: string): boolean {
  return scheduleApproval(raw, name, hostname).ok;
}

// Where a model-free check runs from: the steward-checks folder dotfiles deploys (personal profile). STEWARD_CHECKS_DIR replaces it (the tests).
function stewardChecksDir(): string {
  return process.env.STEWARD_CHECKS_DIR || path.join(os.homedir(), ".local/share/steward-checks");
}
function skillStateDir(skill: string): string {
  return path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), skill);
}
// True when the skill's own log has an ok `standing-settle` row for this run id (standing.py writes `action`, `outcome` and `run_id` as a string). A missing or unreadable log, or an empty run id, is false.
function settledThisRun(skill: string, runId: string): boolean {
  if (!runId) return false;
  try {
    const file = path.join(skillStateDir(skill), "log.jsonl");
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
// How long a run waits for that row once its first turn ended, and how often it looks. STEWARD_SETTLE_WAIT_MS and STEWARD_SETTLE_POLL_MS replace them (the tests).
const settleWaitMs = () => Number(process.env.STEWARD_SETTLE_WAIT_MS || 120 * 60_000);
async function waitForSettle(skill: string, runId: string, until: number): Promise<boolean> {
  while (!settledThisRun(skill, runId)) {
    if (!runId || Date.now() >= until) return false;
    await timers.setTimeout(Number(process.env.STEWARD_SETTLE_POLL_MS || 30_000));
  }
  return true;
}
// Reads the ledger with standing.py's own reader, so a file its ack would refuse is refused here too. That script ships to the work profile, whose files must not change, so it is imported as it is, not given a new command.
// Prints the last settled run and the rows whose `pending` is this run: the rows the ack clears, read from the same ledger. (A finding closed since the settle has no `pending` left. One closed between the message and the ack was sent and stays closed.)
const PENDING_ROWS = `import json, sys
sys.path.insert(0, sys.argv[1])
import standing
header, rows = standing.read_ledger()
print(json.dumps({"settled": header.get("run_id", ""), "rows": [r for r in rows if r["pending"] == sys.argv[2]]}))`;
type LedgerRow = { id: string; first_seen: string; words: string; target: string; verdict: string; evidence: string; reason?: string };
// Why settle sends each finding, by id, from the text of its NEW.tsv. Empty when that is not the table settle writes. It never decides what is sent: the ledger does.
export function sendReasons(newTsv: string): Map<string, string> {
  const [columns, ...rows] = newTsv.split("\n").map((line) => line.split("\t"));
  const [id, reason] = [columns.indexOf("id"), columns.indexOf("reason")];
  return new Map(id < 0 || reason < 0 ? [] : rows.map((cells) => [cells[id], cells[reason] ?? ""]));
}
// settle's reasons in the words of its own summary line. One this code does not know is shown as it is.
function reasonWords(reason = ""): string {
  if (reason.startsWith("resend")) return "re-sent";
  return reason === "redeliver" ? "redelivered" : reason || "reason not known";
}
function countBy(words: string[]): string {
  return [...new Set(words)].map((w) => `${words.filter((x) => x === w).length} ${w}`).join(", ");
}
// The message for the rows a settled run has to send, or HEALTHY when there are none. `first_seen` is the day the finding got its verdict: standing.py moves it when the verdict changes. `notRead` is what the audit could not read; undefined means that is not known, which is not the same as none.
export function findingsMessage(send: LedgerRow[], notRead: string[] | undefined, ledgerFile: string): string {
  if (!send.length) return "HEALTHY";
  const counts = `${countBy(send.map((r) => reasonWords(r.reason)))}; ${countBy(send.map((r) => r.verdict))}`;
  return [
    `Findings: ${send.length} (${counts}). Not read: ${notRead?.length ?? "not known"}. Every open finding: ${ledgerFile}`,
    ...send.map((r) => `\n${r.id} ${reasonWords(r.reason)}, ${r.verdict} since ${r.first_seen}: ${r.target}\nasked: ${r.words}\nfound: ${r.evidence}`),
    ...(notRead?.length ? [`\nNot read:\n${notRead.join("\n")}`] : []),
  ].join("\n");
}
// Throws when the ledger is damaged or was last settled by another run: it is never guessed at.
async function settledReport(skill: string, runId: string): Promise<string> {
  const dir = path.join(skillStateDir(skill), "standing");
  const ledgerFile = path.join(dir, "open.tsv");
  // -B: no compiled file is left in the skill's folder. No output cap: the list is as long as the backlog, and a run that fails on a long one leaves it longer.
  const r = await runCommandResult(pythonBin(), ["-I", "-B", "-c", PENDING_ROWS, path.join(stewardSkillsDir(), skill, "scripts"), runId], { timeout: 120_000, maxBuffer: Infinity, env: { ...process.env, PATH: checkPath() } });
  if (r.code !== 0) throw new Error(lastLineOf(r.stderr) || `the ledger reader exited ${r.code}`);
  const { settled, rows } = JSON.parse(r.stdout);
  if (settled !== runId) throw new Error(`${ledgerFile} was not last settled by run ${runId}`);
  // The audit writes both files on every run. One that is gone or cannot be read holds no finding back: the message says that part is not known.
  const runFile = (name: string) => {
    try {
      return fs.readFileSync(path.join(dir, "runs", runId, name), "utf8");
    } catch {
      return undefined;
    }
  };
  const reasons = sendReasons(runFile("NEW.tsv") ?? "");
  const notRead = runFile("NOT-READ.txt")?.split("\n").filter((line) => line.trim());
  return findingsMessage(rows.map((r: LedgerRow) => ({ ...r, reason: reasons.get(r.id) })), notRead, ledgerFile);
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
  | { kind: "skill-script"; skill: string; script: string; args: string[]; timeoutMs: number }
  // intentReplay(), below: picks the merged PRs and runs review-intent on each. Its result has a `report`; it is `finding`, and no model starts, when no PR could be checked.
  | { kind: "intent-replay" };

// ---- steward-retro-intent-replay: which merged PRs it checks, and what it says about them. Code does this, so the report cannot say that a PR was checked when it was not. ----

// What this file puts in a steward's report itself: `top` above the model's own words and `rest` below them. A `finding` is told to the owner even when the model found nothing.
interface RunReport {
  top: string;
  rest: string;
  finding: boolean;
}
const REPLAY_MAX = 10;
// A merged PR as GitHub's search gives it.
interface MergedPr {
  number: number;
  body: string;
  mergedAt: string;
  repository: { nameWithOwner: string };
}
interface ReplayList {
  picked: string[];
  later: string[];
  without: string[];
}
interface ReplayCheck {
  pr: string;
  code: number;
  why: string;
}
const MERGED_PRS_QUERY =
  "query($q: String!, $endCursor: String) { search(query: $q, type: ISSUE, first: 50, after: $endCursor) { issueCount pageInfo { hasNextPage endCursor } nodes { ... on PullRequest { number body mergedAt repository { nameWithOwner } } } } }";
// Sorts the PRs merged since `since` (ms) by full name, newest first: `picked`, the newest REPLAY_MAX that name an approved request (an `Intent:` line, as review-intent reads it); `later`, the others that name one; `without`, those that name none.
export function pickReplayPrs(prs: MergedPr[], since: number): ReplayList {
  const merged = prs.filter((pr) => Date.parse(pr.mergedAt) >= since).sort((a, b) => Date.parse(b.mergedAt) - Date.parse(a.mergedAt));
  const named = (pr: MergedPr) => /^Intent:/m.test(pr.body);
  const names = (list: MergedPr[]) => list.map((pr) => `${pr.repository.nameWithOwner}#${pr.number}`);
  return { picked: names(merged.filter(named).slice(0, REPLAY_MAX)), later: names(merged.filter(named).slice(REPLAY_MAX)), without: names(merged.filter((pr) => !named(pr))) };
}
// "owner/a #2, #1; owner/b #7": each repository once.
function numbersByRepo(names: string[]): string {
  const repos = new Map<string, string[]>();
  for (const name of names) {
    const [repo, number] = name.split("#");
    repos.set(repo, [...(repos.get(repo) ?? []), `#${number}`]);
  }
  return [...repos].map(([repo, numbers]) => `${repo} ${numbers.join(", ")}`).join("; ");
}
// `unlisted`: how many merged PRs GitHub counted and did not list (its search stops at 1000).
export function replayReport(checks: ReplayCheck[], { later, without }: ReplayList, unlisted = 0): RunReport {
  const bad = checks.filter((check) => check.code !== 0);
  const top = checks.length === 0 ? "0 checked: no PR merged in the last 7 days names an approved request." : `${checks.length - bad.length} checked.${bad.length ? ` Picked but not checked (${bad.length}): ${bad.map((check) => `${check.pr} (${check.why})`).join("; ")}.` : ""}`;
  const others = later.length + without.length;
  const rest = [
    others ? `Other PRs merged in the last 7 days, not checked: ${others}.` : "No other PR was merged in the last 7 days.",
    ...(later.length ? [`They name an approved request, but there are ${REPLAY_MAX} newer ones (${later.length}): ${numbersByRepo(later)}.`] : []),
    ...(without.length ? [`They name no approved request (${without.length}): ${numbersByRepo(without)}.`] : []),
    ...(unlisted > 0 ? [`GitHub counted ${unlisted} more merged PRs than it listed: their numbers are not known.`] : []),
  ].join("\n");
  return { top, rest, finding: checks.length === 0 || bad.length > 0 };
}
// Exit 0 of review-intent is the only pass. --skip-record-check: its exit code then says one thing, whether the approved request can be read and verified. The checks it leaves out judge a PR before its merge or start a model.
async function intentReplay(env: Record<string, string>): Promise<PrecheckResult> {
  const runTool = (bin: string, args: string[], timeout: number) => runCommandResult(bin, args, { timeout, env: { ...process.env, PATH: checkPath(), GH_CALLER: "steward-retro-intent-replay", ...env } });
  const why = (r: { code: number; stderr: string; timedOut: boolean }) => (r.timedOut ? "it ran out of time" : `exit ${r.code}: ${r.stderr.trim().replace(/\s+/g, " ").slice(0, 300) || "no message"}`);
  const since = Date.now() - 7 * DAY_MS;
  const search = `q=user:cartwmic is:pr is:merged merged:>=${new Date(since).toISOString().slice(0, 10)}`;
  const found = await runTool("gh", ["api", "graphql", "--paginate", "-f", search, "-f", `query=${MERGED_PRS_QUERY}`, "--jq", ".data.search | {count: .issueCount, prs: .nodes}"], 120_000);
  let list: ReplayList;
  let unlisted: number;
  try {
    if (found.code !== 0) throw new Error(why(found));
    const pages = found.stdout.split("\n").filter(Boolean).map((line) => JSON.parse(line) as { count: number; prs: MergedPr[] }); // one page a line
    const prs = pages.flatMap((page) => page.prs);
    list = pickReplayPrs(prs, since);
    unlisted = pages[0].count - prs.length;
  } catch (err) {
    const top = `0 checked: the list of merged PRs could not be read (${(err as Error).message}).`;
    return { status: "finding", text: "", detail: "", runId: 0, report: { top, rest: "", finding: true } };
  }
  const checks = await Promise.all(
    list.picked.map(async (pr) => {
      const r = await runTool("review-intent", ["--pr", pr, "--skip-record-check"], 5 * 60_000);
      return { pr, code: r.code, why: r.code === 0 ? "" : why(r), block: r.stdout.trim() };
    }),
  );
  const passed = checks.filter((check) => check.code === 0);
  return { status: passed.length ? "wake" : "finding", text: passed.map((check) => `### ${check.pr}\n${check.block}`).join("\n\n"), detail: "", runId: 0, report: replayReport(checks, list, unlisted) };
}

// ---- the other linked computers of a look-back job (look-back.ts) ----

const HelperReturns = Schema.Struct({
  status: Schema.Literals(["read", "not-read"]),
  json: Schema.String,
  check: Schema.String,
  mistakes: Schema.Array(Schema.Struct({ what: Schema.String, count: Schema.Number, where: Schema.String, fix: Schema.String })),
  why: Schema.String,
});
// The list says which computers; T3 starts one helper on each, side by side, and stops it at the time limit. One that cannot be reached is an answer here, not a stopped run. A list or a settings file that cannot be read gives `failed`.
function* readComputers(name: string, reads: NonNullable<StewardSpec["reads"]>, isMonday: () => boolean, appendLog: typeof appendWorkflowLog) {
  const setUp = yield* step(
    "read-computer-list",
    { returns: Schema.Struct({ failed: Schema.String, here: Schema.String, days: Schema.Number, program: Schema.String, computersJson: Schema.String }) },
    Effect.gen(function* () {
      try {
        const listed = linkedComputers(fs.readFileSync(approvalsPath(), "utf8"));
        const scout = loadSeatModels().scout;
        const computers = listed.map((c) => ({ ...c, label: c.model ? `${c.model.model} in ${c.model.instanceId}` : scout.label, model: c.model ?? modelOf(scout) }));
        const program = fs.readFileSync(path.join(stewardChecksDir(), "count_days.py"), "utf8");
        return { failed: "", here: stewardHostname(), days: reads === "day" && !isMonday() ? 1 : 7, program, computersJson: JSON.stringify(computers) };
      } catch (err) {
        const failed = String((err as Error).message ?? err).slice(0, 240);
        appendLog(name, "config-failed", failed);
        return { failed, here: "", days: 0, program: "", computersJson: "[]" };
      }
    }),
  );
  const { failed, here, days, program } = setUp;
  const computers = JSON.parse(setUp.computersJson) as Array<LinkedComputer & { label: string }>;
  const readings: Reading[] = yield* Effect.all(
    computers.map((c) =>
      Effect.gen(function* () {
        const result = yield* agent.try(`read-${c.name}`, {
          environment: c.id,
          project: c.folder,
          model: c.model,
          title: `${name}: read this computer`,
          brief: helperBrief(c.label, program, days, reads === "day"),
          returns: HelperReturns,
          timeout: "10 minutes",
        });
        return readingOf(c.name, result as { outcome: string; value?: HelperResult; reason?: unknown }, program, days);
      }),
    ),
    { concurrency: "unbounded" },
  );
  return { failed, here, readings };
}

// ---- a try-out of a look-back job: `t3 workflow start <job> --input '{"tryOut":true}' --key <key>` ----

// One whole run at any time, on the job's own computer. Its rows and its report stay in a folder of its own, and it tells nobody. `monday`: the Monday version of a job that has one.
interface TryOut {
  monday: boolean;
}
const tryOutDir = () => skillStateDir("look-back-try-out");
// The input of a run. The schedule's own input, or none, is the real run. Any other input than exactly a try-out is an error, so a mistyped one never becomes a real run.
function tryOutOf(spec: StewardSpec, input: Record<string, unknown>): TryOut | undefined {
  const keys = Object.keys(input);
  if (keys.every((k) => k === "scheduledAt")) return undefined;
  const known = spec.mondayTask ? ["tryOut", "monday"] : ["tryOut"];
  if (!keys.includes("tryOut") || keys.some((k) => !known.includes(k) || input[k] !== true)) throw new Error(`a try-out of this job takes ${known.map((k) => `"${k}": true`).join(" and ")}, and nothing else; nothing was started`);
  return { monday: input.monday === true };
}
const appendTryOutLog: typeof appendWorkflowLog = (name, outcome, detail = "", extra = {}, detailMax = 240) => {
  fs.mkdirSync(tryOutDir(), { recursive: true });
  fs.appendFileSync(path.join(tryOutDir(), "runs.jsonl"), JSON.stringify({ utc: new Date().toISOString(), workflow: name, action: "try-out", outcome, detail: detail.slice(0, detailMax), ...extra }) + "\n");
};
// `limited`: a check keeps the thread read-only (hooks/caller_limits.py). It does not for the Monday check, which starts reviewers.
const tryOutRule = (limited: boolean) =>
  "This is a try-out, and this part goes before anything above that says otherwise. Stopped by code: this workflow sends no card, notice or message for this run, and writes its result only to a log for try-outs" +
  (limited ? ", and a check keeps you read-only. Asked of you as well: " : ". Only asked of you, nothing stops you: ") +
  "publish no page, write no comment, send no message, change nothing, and tell the same to every agent you start. Put the full text of what you would have published in your reply.";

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
  // Per-turn timeout string (default "10 minutes"; longer for multi-PR Monday retro jobs).
  timeout?: string;
  precheck?: Precheck;
  // The job also covers the computers of `look_back_computers` in schedule-approvals.yaml. `day`: a helper counts the last day there (on Mondays the last 7) and names mistakes that repeat. `week`: it only counts, the last 7 days.
  reads?: "day" | "week";
  // It can be tried out (TryOut).
  tryOut?: true;
  // `coordinator`: a reply that is not HEALTHY goes to the Coordinator thread as one plain message (`sendToThread`) and opens no card. `deliverHeader` starts the message (default `<name>:`).
  deliver?: "coordinator";
  deliverHeader?: string;
  // Run once after a delivered message, in its own journaled step: `python3 -I <skills>/<skill>/scripts/<script> <args> --run-id <the precheck's run id>`. A failure logs `ack-failed` and does not fail the run. A message whose text was partly lost is not acked: the next run sends its findings again.
  // The message is settledReport's, never the reply of the turn; the script acks it once it is delivered.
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
// Most tasks are read-only scouts; the Monday intent replay runs on the Lead seat and publishes one shartifacts page. None of them tells a model to run a retired command.
const SCOUT_RULE = "Read-only: change nothing.";
// The Monday intent replay publishes exactly one page on shartifacts (as the legacy retro lead did); everything else stays forbidden.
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
    // The `burn-daily` run (burn-check.ts --always) wakes the steward with the reading every morning, and that reading is all it reports. The check is optional, so a morning without a reading still wakes it: it then says so.
    precheck: { kind: "steward-check", script: "burn-check.ts", args: ["--always"], schedule: "burn-daily", optional: true, timeoutMs: 300_000 },
    task:
      "Daily weekly-limit warning: say whether an account's weekly limit would run out before it resets, at the pace in the reading below. " +
      "The `Check output:` section is the whole evidence: which accounts, how much is used, the pace, when the limit runs out and when it resets. Report only an account that would run out before its reset, with those numbers. " +
      "If there is no `Check output:` section, or it says that the limits hub or an account could not be read, say plainly that the burn-rate reading is missing (and for which account, if only one) and that today's limits are not checked. Never reply HEALTHY then, and never guess a number. " +
      `${SCOUT_RULE} Reply HEALTHY only when there is a reading for every account and no limit would run out before its reset.`,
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
      `Say which account, when it runs out against when it resets, and which work to cut or defer to close the gap. ${SCOUT_RULE} Reply HEALTHY only if the numbers below show no real gap.`,
  },
  {
    name: "steward-retro",
    threadKey: "steward-retro",
    trigger: daily("17:30"),
    timeout: "20 minutes",
    project: SCRATCH_PROJECT,
    reads: "day",
    tryOut: true,
    task:
      "Daily retro of today's agent work: find recurring mistakes and friction (the same correction twice, repeated review findings, failed or stalled runs) " +
      "from ~/.local/state/agent-ops/*.jsonl and today's session records, and from the retro repo ~/git/retro when it has anything newer (its entry point is ~/git/retro/src/retro-cli/main.ts). Read-only: change nothing. " +
      "The brief also has the counts, and the mistakes that repeat, of the other computers over the same time. Look for patterns there and across the computers too: many failed runs, jobs or landings on one of them are a pattern. Name the computer with every number that is not from this one. " +
      "This workflow writes above and below your reply which computers were read and what is missing there: do not write that yourself. Name each pattern with evidence and a suggested fix; otherwise reply NONE.",
    mondayTask:
      "It is Monday: also do the weekly retro over the last 7 days, and say which patterns repeat across days, not only today's. The latest weekly mistakes report URL is in the `steward-retro-mistakes-report` row of ~/.local/state/agent-ops/workflows.jsonl (its detail): read that page too.",
  },
  {
    name: "steward-retro-mistakes-report",
    threadKey: "steward-retro-mistakes-report",
    trigger: daily("07:30"),
    weekday: 1,
    project: SCRATCH_PROJECT,
    reads: "week",
    tryOut: true,
    // Runs the weekly report and logs the page URL. It never wakes a model, as the legacy mistakes-weekly check never woke the lead; the task is only used if a later change makes the check wake.
    precheck: { kind: "mistakes-report", timeoutMs: 15 * 60_000 },
    task: `Read the weekly mistakes report named below and report the patterns that repeat. ${SCOUT_RULE} Reply NONE if there is nothing new.`,
  },
  {
    name: "steward-retro-intent-replay",
    threadKey: "steward-retro-lead",
    trigger: daily("08:00"),
    weekday: 1,
    timeout: "60 minutes",
    project: SCRATCH_PROJECT,
    precheck: { kind: "intent-replay" },
    tryOut: true,
    task:
      "Weekly intent replay (Mondays): find merged PRs that depart from what the owner approved. This workflow has picked the PRs and run `review-intent` on each; the check output below has each PR with its Owner intent block. Do not pick other PRs, and do not run `review-intent` yourself. " +
      "For each PR in the check output, run one fresh Opus reviewer on its merged head against its block. " +
      "This workflow adds to your reply how many PRs were checked and the numbers of all that were not: do not write that yourself. " +
      "Publish one page of the departures on shartifacts, each with its PR link, and put the page link in your reply. " +
      `${PUBLISH_PAGE_RULE} Reply NONE, and publish no page, if no PR departs from its intent.`,
  },
  {
    name: "steward-obligations",
    threadKey: "steward-obligations",
    trigger: daily("04:00"),
    // A day of the owner's messages is a few reading and checking helpers; a run of more than an hour means the check reads too much.
    timeout: "120 minutes",
    project: SCRATCH_PROJECT,
    // standing.py inputs is the model-free check: it prints `wake: false` when the owner wrote nothing, nothing is due a re-send and nothing sent is unacknowledged. When it wakes it has already written the owner's messages and their answers.
    precheck: { kind: "skill-script", skill: "auditing-obligations", script: "standing.py", args: ["inputs"], timeoutMs: 600_000 },
    deliver: "coordinator",
    deliverHeader: "steward-obligations: unvouched leads, check live state before acting.",
    ack: {
      skill: "auditing-obligations",
      script: "standing.py",
      args: ["ack"],
    },
    task:
      "Daily audit of what the owner asked and was promised, with the auditing-obligations skill (its scripts are in ~/.local/share/agent-harness/canonical/skills/auditing-obligations/scripts/; read its SKILL.md, step list and `Standing audits` section first). " +
      "Take OUT, the window and the counts from the check output below: standing.py inputs has already written the owner's messages and the answers to them, one file per thread, with ADAPT-ARGS.txt, THREADS.tsv, NOT-READ.txt and OPEN-TARGETS.tsv, into OUT. Read no other thread and no session record as a source. " +
      "1. Save, as JSON per references/inputs.md into OUT/extra/, the owner's shartifacts comments that changed in the window (the `comments` key alone, not the page). Pull requests and Plane items are no source: the helpers read them live in step 4 to see whether a thing was done. Name anything you could not fetch in OUT/NOT-READ.txt. " +
      "2. Run `python3 -I <skill>/scripts/standing.py carry --out OUT`. " +
      "3. Run adapt_inputs.py with the contents of OUT/ADAPT-ARGS.txt plus one flag for each file in OUT/extra/. Extract with read-only Haiku helpers, one for each file of OUT/sources/, giving each OUT/OPEN-TARGETS.tsv: a restated ask reuses the exact target text of an open row. Leave each row's `source` as the `file` or the `origin` from SOURCES.tsv. " +
      "4. Merge the extract output AND OUT/carry.tsv together with merge_obligations.py into OUT/OBLIGATIONS.tsv (settle refuses when a carried row is missing), shard it, and probe every shard with a handful of read-only helpers into OUT/VERDICTS.tsv. The helpers of one step start together, in one message. When there is nothing to extract, merge carry.tsv alone; when there is nothing at all, use `settle --empty`. " +
      "5. Run `python3 -I <skill>/scripts/standing.py settle --out OUT`. On a refusal, fix the cause it names and run it again; never edit the ledger by hand. " +
      "Do not end your turn, and do not reply, until every helper has returned and `standing.py settle` has succeeded: run helpers in the foreground, or wait for every background task; never reply with a progress note. Then reply SETTLED and nothing else: the findings are sent from settle's own output, not from your reply. " +
      "Do not vouch or publish a report. Read-only except OUT and the ledger the script keeps: change no repo, thread or Plane item.",
  },
  {
    name: "steward-board-grooming",
    threadKey: "steward-board-grooming",
    trigger: daily("07:00"),
    project: SCRATCH_PROJECT,
    task:
      "Daily board hygiene on GitHub and Plane: stale PRs and issues, items with no owner or no next step, and drift between a PR and its issue. Before you list a GitHub issue, or a Plane item that mirrors one, read the issue's GitHub label names; if it is labelled parked, do not list it until the label is removed. " +
      `${SCOUT_RULE} If you keep your own notes, as before, save them with the shell in your working folder: you have no file tool. List each item with its link. ${REPLY_RULE}`,
  },
  {
    name: "steward-board-gaps",
    threadKey: "steward-board-grooming",
    trigger: daily("07:20"),
    minDaysSinceLastRun: 3,
    project: SCRATCH_PROJECT,
    task:
      "Review gaps, every third day: find work that is done (a merged PR or a closed Plane item) but has no review and no follow-up ask recorded, and say for each whether a review is needed or why none is. " +
      `${SCOUT_RULE} If you keep your own notes, as before, save them with the shell in your working folder: you have no file tool. List each item with its link. ${REPLY_RULE}`,
  },
];

// ---- model-free prechecks ----

interface PrecheckResult {
  status: "wake" | "quiet" | "failed" | "unavailable" | "finding";
  text: string;
  detail: string;
  // The id the check was given as its `run.id` (0 when the precheck has no check input); the steward's log rows for this run repeat it as `run_id`.
  runId: number;
  report?: RunReport;
}


// `computers`: which computers were read, for a report that says it at its top. `readings`: their numbers, for its tables.
async function runPrecheck(spec: StewardSpec, computers: string, readings: Reading[], tryOut?: TryOut): Promise<PrecheckResult> {
  const pre = spec.precheck!;
  const now = new Date();
  const runId = pre.kind === "steward-check" || pre.kind === "skill-script" ? now.getTime() : 0;
  const fail = (detail: string): PrecheckResult => ({ status: pre.kind === "steward-check" && pre.optional ? "unavailable" : "failed", text: "", detail: detail.slice(0, 240), runId });
  if (pre.kind === "intent-replay") return intentReplay(tryOut ? { AGENT_HARNESS_GUARD_LOG: path.join(tryOutDir(), "guard.jsonl") } : {});
  if (pre.kind === "mistakes-report") {
    const bin = process.env.STEWARD_MISTAKES_REPORT_BIN || path.join(os.homedir(), ".local/bin/mistakes-report");
    if (!fs.existsSync(bin)) return fail(`mistakes-report is not installed (${bin})`);
    const own = path.join(tryOutDir(), "mistakes-report");
    if (tryOut && fs.existsSync(skillStateDir("mistakes-report"))) fs.cpSync(skillStateDir("mistakes-report"), own, { recursive: true }); // it compares with the saved weeks
    const r = await runCommandResult(bin, ["--computers", computers, "--others", JSON.stringify(readings.map(({ name, notRead, counts }) => ({ name, notRead, counts }))), ...(tryOut ? ["--no-publish", "--state-dir", own] : [])], { timeout: pre.timeoutMs, env: { ...process.env, PATH: checkPath() } });
    if (r.code !== 0) return fail(lastLineOf(r.stderr) || `mistakes-report exited ${r.code}`);
    const url = lastLineOf(r.stdout);
    const page = path.join(own, "page.html");
    if (tryOut) return url === `page written to ${page}` ? { status: "quiet", text: "", detail: page, runId } : fail("mistakes-report did not say that it only wrote the page");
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
      // A record keeps the fields it does not know, so tryOutOf sees them; T3 drops them from a struct.
      payload: spec.tryOut ? Schema.Record(Schema.String, Schema.Unknown) : Schema.Struct({}),
      returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
      triggers: [spec.trigger],
    },
    Effect.fn(function* (payload: Record<string, unknown>) {
      let tryOut: TryOut | undefined;
      try {
        tryOut = spec.tryOut && tryOutOf(spec, payload);
      } catch (err) {
        return { outcome: "bad-input", summary: (err as Error).message };
      }
      // Every row of this run goes through this name, so no row of a try-out can reach the real log.
      const appendWorkflowLog = tryOut ? appendTryOutLog : appendRealLog;
      const isMonday = () => (tryOut ? tryOut.monday : new Date().getDay() === 1);
      // Per run, never shared between runs: a thread id cached in the module would outlive a replaced id.
      const getOwner = ownerGetter(helpers, spec.name);
      // Every way the run can end goes through here: a failure is told to the Coordinator thread, a routine end sends nothing.
      const end = (result: { outcome: string; summary: string }) =>
        Effect.gen(function* () {
          if (!tryOut && isNoticeOutcome(result.outcome)) yield* helpers.notifyRunEnd(yield* getOwner(), { outcome: result.outcome, summary: result.summary });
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
      if (!tryOut && (spec.weekday !== undefined || spec.minDaysSinceLastRun !== undefined)) {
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

      // The rows of the rest of this run repeat the check's run id (`run_id`), so a row in steward-checks.jsonl matches the row of the run that called the check, and the computers that were read and not read (`read`, `not_read`).
      let runExtra: Record<string, unknown> = {};
      let ownReport: RunReport | undefined; // see RunReport
      let readings: Reading[] = [];
      if (spec.reads) {
        const others = yield* readComputers(spec.name, spec.reads, isMonday, appendWorkflowLog);
        if (others.failed) return yield* end({ outcome: "config-failed", summary: others.failed });
        readings = others.readings;
        ownReport = computersReport(others.here, readings);
        runExtra = { read: [others.here, ...readings.filter((r) => r.counts).map((r) => r.name)], not_read: readings.filter((r) => !r.counts).map((r) => r.name) };
      }

      // The model-free check, when the steward has one. Quiet: logged, no model. Failed: logged as `precheck-failed` (the watchdog alerts on it), no model. Wake: its text goes into the brief.
      let checkText = "";
      if (spec.precheck) {
        const pre = yield* step(
          "run-precheck",
          { returns: Schema.Struct({ status: Schema.String, text: Schema.String, detail: Schema.String, runId: Schema.Number, report: Schema.optionalKey(Schema.Struct({ top: Schema.String, rest: Schema.String, finding: Schema.Boolean })) }) },
          Effect.gen(function* () {
            const r = yield* Effect.promise(() => runPrecheck(spec, ownReport?.top ?? "", readings, tryOut));
            const withRun = r.runId ? { ...runExtra, run_id: r.runId } : runExtra;
            if (r.status === "failed") appendWorkflowLog(spec.name, "precheck-failed", r.detail, withRun);
            else if (r.status === "unavailable") appendWorkflowLog(spec.name, "precheck-unavailable", r.detail, withRun);
            else if (r.status === "quiet") appendWorkflowLog(spec.name, "precheck-quiet", r.detail, withRun);
            return r;
          }),
        );
        if (pre.status === "failed") return yield* end({ outcome: "precheck-failed", summary: pre.detail });
        // A quiet check with something about the computers to tell: its own row (above) has its detail, and the finding says it too.
        if (pre.status === "quiet" && ownReport?.finding) return yield* tellFinding([ownReport.top, pre.detail, ownReport.rest].filter(Boolean).join("\n"));
        if (pre.status === "quiet") return { outcome: "precheck-quiet", summary: pre.detail };
        checkText = pre.status === "wake" ? pre.text : "";
        if (pre.runId) runExtra = { ...runExtra, run_id: pre.runId };
        ownReport = pre.report ?? ownReport;
        if (ownReport && pre.status === "finding") return yield* tellFinding([ownReport.top, ownReport.rest].filter(Boolean).join("\n")); // nothing for a model to do
      }

      // The scout seat's model comes from ~/.config/agent-harness/seat-models.json, and the steward's saved thread from steward-threads.json, both read in one journaled step.
      // A missing or invalid ~/.config/agent-harness/seat-models.json ends this run only; the other workflows in this file are not affected.
      const seat = isLeadJob(spec.name) ? "lead" : "scout";
      const loaded = yield* step(
        "load-steward-thread",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, scoutJson: Schema.String, label: Schema.String, threadId: Schema.String, monday: Schema.Boolean }) },
        Effect.gen(function* () {
          try {
            const seatEntry = loadSeatModels()[seat];
            // The check that keeps a job read-only (hooks/caller_limits.py) runs in these two apps only.
            if (seat === "scout" && !["claude", "antigravity"].includes(harnessOfInstance(seatEntry.instanceId) ?? "")) {
              throw new Error(`the model row for read-only jobs (scout) points to ${seatEntry.instanceId}, where nothing keeps a read-only job read-only: use a Claude or Antigravity instance`);
            }
            const rawId = tryOut ? "" : readStewardThreads()[spec.threadKey]; // a try-out has a new thread, and does not save it
            const threadId = typeof rawId === "string" ? rawId.trim() : "";
            return { ok: true, detail: "", scoutJson: JSON.stringify(modelOf(seatEntry)), label: seatEntry.label, threadId, monday: isMonday() };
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
      const seatTitle = seat === "lead" ? "Lead" : "Scout";
      const turnTimeout = spec.timeout ?? "10 minutes";
      // One line that lets the steward report a problem it can work around, then carry on (agent-report writes one line to a log; nobody answers it). RUN and STAGE are single-quoted, a `'` inside escaped.
      const shq = (v: string) => "'" + v.split("'").join("'\\''") + "'";
      const reportLine = `If something blocks or hampers you and you can still go on (a tool fails, this brief is wrong, a limit is too tight, access is missing), run \`agent-report ${shq(spec.name)} 'run-steward' ${seat} "one line"\`, then keep working. Whatever it prints, carry on; do not stop or ask. Nothing answers it; it is read later.`;
      // Scout is a model setting with no role file, so the brief itself carries the standing rules of a daily read.
      const dailyRule = seatTitle === "Scout" ? "This is one thread, continued on every run: read your earlier turns first and report only what changed. Give the source of every number.\n" : "";
      const brief = `Seat: ${seatTitle} — ${loaded.label}\n${dailyRule}${spec.task}${loaded.monday && spec.mondayTask ? ` ${spec.mondayTask}` : ""}${tryOut ? `\n\n${tryOutRule(seat === "scout")}` : ""}\n\n${reportLine}${readings.length ? `\n\n${computersBrief(readings)}` : ""}${checkText ? `\n\nCheck output:\n${checkText}` : ""}`;
      const fresh = { project: spec.project, model: seatModel, title: tryOut ? `${spec.name} (try-out)` : spec.name, brief, timeout: turnTimeout };

      // Continue the saved thread.
      // - If the turn failed on a live thread (`reused.thread` is attached, e.g. turn timeout or transient provider error),
      //   keep the saved threadId, log `turn-failed`, and stop without spawning a second thread.
      // - Only when the thread itself could not be started (`!reused.thread`, e.g. deleted thread) fall back to `run-steward-new-thread`.
      // - A new thread is saved as soon as it exists, whether or not its first turn worked (`agent.try` hands the thread back on a failed turn), so a failed first turn never leaves
      //   no saved thread and a fresh one on the next run. `thread-saved` is logged inside the journaled save step, once per new thread (a resumed run does not re-run a finished step).
      //   It is not a failure outcome (`isWorkflowFailureOutcome`) and not in `COMPLETED_OUTCOME`, so the watchdog and `completedWithin` ignore it.
      let res: { value?: unknown; thread?: { threadId?: string } } | undefined;
      if (loaded.threadId) {
        // A continued thread keeps its old model, so give it today's row first. If that fails, the run goes on: a lost thread is handled below, and the log says the model may be old.
        yield* step(
          "set-thread-model",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            const set = yield* Effect.promise(() => setThreadModel((bin, args, opts) => runCommandResult(bin, args, { ...opts, env: { ...process.env, PATH: checkPath() } }), loaded.threadId, seatModel));
            if (!set.ok) appendWorkflowLog(spec.name, "thread-model-not-set", set.detail, { ...runExtra, threadId: loaded.threadId });
            return { ok: set.ok };
          }),
        );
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
          if (tryOut || !threadId || threadId === loaded.threadId) return { saved: false };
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

      let reply = String(res?.value ?? "").trim();
      // A steward with an ack reports from its settled output only. Its helpers can outlive the first turn, so that turn's reply (a progress note, HEALTHY, nothing) says nothing about the audit: wait for the
      // settle row of THIS run, then write the message from the settled rows (settledReport). No model writes it, so what is acked is what was sent. No row in time, or no message: nothing is sent or acked,
      // the Coordinator is told, and the next run's check still sees the unacked findings.
      // The deadline has its own journaled step, so a restart during the wait does not start it again.
      if (spec.ack) {
        const ack = spec.ack;
        const settleRunId = String(runExtra.run_id ?? "");
        const deadline = yield* step(
          "settle-deadline",
          { returns: Schema.Struct({ until: Schema.Number }) },
          Effect.gen(function* () {
            return { until: Date.now() + settleWaitMs() };
          }),
        );
        const settled = yield* step(
          "check-settled",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            const ok = yield* Effect.promise(() => waitForSettle(ack.skill, settleRunId, deadline.until));
            if (!ok) appendWorkflowLog(spec.name, "incomplete", "standing.py settle did not complete for this run; nothing was sent", { ...runExtra, threadId });
            return { ok };
          }),
        );
        if (!settled.ok) return yield* end({ outcome: "incomplete", summary: "the audit did not finish (no standing.py settle for this run); no findings were sent" });
        const report = yield* step(
          "read-report",
          { returns: Schema.Struct({ ok: Schema.Boolean, text: Schema.String }) },
          Effect.gen(function* () {
            const got = yield* Effect.promise(() => settledReport(ack.skill, settleRunId).then(
              (text) => ({ ok: true, text }),
              (err) => ({ ok: false, text: `the audit settled but its findings could not be read: ${String((err as Error).message ?? err)}`.slice(0, 240) }),
            ));
            if (!got.ok) appendWorkflowLog(spec.name, "report-failed", got.text, { ...runExtra, threadId });
            return got;
          }),
        );
        if (!report.ok) return yield* end({ outcome: "report-failed", summary: report.text });
        reply = report.text;
      }
      const allClear = isHealthyReply(reply); // an empty reply counts as one
      const needsAttention = !allClear || ownReport?.finding === true;
      // An all-clear of the model does not stand over a finding of this file.
      if (ownReport) reply = [ownReport.top, allClear && ownReport.finding ? "" : reply, ownReport.rest].filter(Boolean).join("\n");
      if (!needsAttention) {
        yield* step(
          "log-result",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "healthy", reply, runExtra, ownReport && Infinity);
            return { ok: true };
          }),
        );
        return { outcome: "healthy", summary: summaryOf(reply) };
      }
      return yield* tellFinding(reply);

      // From here on: how a finding is logged and told. A function, because a check that found something for the owner and nothing for a model comes here without a turn.
      // With an `ownReport` nothing is cut from the row or the summary: they are where its numbers are read.
      function summaryOf(text: string): string {
        return ownReport ? text : text.slice(0, 500);
      }
      function* tellFinding(reply: string) {
        // The finding is logged in its own step BEFORE the owner is asked: a flag nobody answers must still leave its record and must not hold the run open forever.
        yield* step(
          "log-flagged",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "flagged", reply, { ...runExtra, ...(startsWithAllClear(reply) ? { healthyPrefix: true } : {}) }, ownReport && Infinity);
            return { ok: true };
          }),
        );
        if (tryOut) return { outcome: "flagged", summary: summaryOf(reply) };
        // `deliver: "coordinator"`: one plain message to the Coordinator thread, no card. The send and the ack are two journaled steps, so a replay after a crash between them runs only the ack and never sends twice.
        // A failed send returns directly: `end()` would send a second notice to the thread whose send just failed (the watchdog alerts on the `-failed` outcome).
        if (spec.deliver === "coordinator") {
          const sent = yield* step(
            "deliver-coordinator",
            { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, whole: Schema.Boolean }) },
            Effect.gen(function* () {
              const coordinator = readThreadId().threadId;
              if (!coordinator) {
                appendWorkflowLog(spec.name, "deliver-failed", "no Coordinator thread id; nothing was sent", runExtra);
                return { ok: false, detail: "no Coordinator thread id; nothing was sent", whole: false };
              }
              const res = yield* Effect.promise(() => deliverNotice("coordinator-reply", coordinator, `${spec.deliverHeader ?? `${spec.name}:`}\n\n${reply}`));
              if (!res.ok) {
                appendWorkflowLog(spec.name, "deliver-failed", res.detail, { ...runExtra, route: res.route });
                return { ok: false, detail: res.detail, whole: false };
              }
              appendWorkflowLog(spec.name, "delivered", `sent to the Coordinator thread (${res.route})`, { ...runExtra, route: res.route });
              if (spec.ack && res.textLost) appendWorkflowLog(spec.name, "ack-failed", "the message was cut and its full text could not be saved; no finding was marked delivered", runExtra);
              return { ok: true, detail: "", whole: !res.textLost };
            }),
          );
          if (!sent.ok) return { outcome: "deliver-failed", summary: sent.detail.slice(0, 500) };
          if (spec.ack && sent.whole) {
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
          return { outcome: "flagged", summary: summaryOf(reply) };
        }
        const flagOpt = yield* helpers.askOwner(
          "steward-flag",
          {
            title: `${spec.name}: ${reply.slice(0, (ownReport?.top.length ?? 0) + 140)}`,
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
          return yield* end({ outcome: "flag-timeout", summary: summaryOf(reply) });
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
        return { outcome: "flagged", summary: summaryOf(reply) };
      }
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
