// Native T3 workflows: 4 standing stewards (x-list, token-efficiency, retro, board-grooming), each on its own durable T3 thread, + 1 crash-aware hourly watchdog (M4, F1.2, F1.3).
// The scout model comes from seats/models.json. Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml inside a journaled step (one-line kill switch).
// An entry may add `hosts: [name, ...]`: it then runs only on a machine whose hostname (STEWARD_HOSTNAME overrides it) is listed; without `hosts:` it runs on any personal host.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";

const { workflow, step, agent, ask, daily, every } = T3;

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

// Whether schedule `name` is approved to run on host `hostname`: `enabled: true`, and, when the entry has `hosts:`, the hostname is on that list (case ignored).
// An entry without `hosts:` runs on any personal host. With `hosts:` and no hostname given, nothing matches. The whole entry is read before deciding, so key order does not matter.
export function isScheduleEnabledInText(raw: string, name: string, hostname?: string): boolean {
  const entry: string[] = [];
  let inTarget = false;
  for (const line of raw.split(/\r?\n/)) {
    const header = line.match(/^  ([A-Za-z0-9_-]+):\s*$/);
    if (header) {
      if (inTarget) break;
      inTarget = header[1] === name;
      continue;
    }
    if (inTarget && /^\S/.test(line)) break;
    if (inTarget) entry.push(line);
  }
  if (!entry.some((l) => /^\s+enabled:\s*true\s*$/.test(l))) return false;
  const hosts = scheduleHosts(entry);
  return hosts === null || (hostname !== undefined && hosts.includes(hostname.trim().toLowerCase()));
}

// This machine's name; STEWARD_HOSTNAME replaces it (the tests).
function stewardHostname(): string {
  return process.env.STEWARD_HOSTNAME || os.hostname();
}

function isScheduleEnabled(name: string): boolean {
  try {
    return isScheduleEnabledInText(fs.readFileSync(APPROVALS_PATH, "utf8"), name, stewardHostname());
  } catch {
    return false;
  }
}

// The one writer of workflows.jsonl. `extra` adds fields to the row and may name a different `action` (the watchdog logs its scans as "watchdog-scan").
function appendWorkflowLog(name: string, outcome: string, detail = "", extra: Record<string, unknown> = {}): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({
      utc: new Date().toISOString(),
      workflow: name,
      action: "scheduled-run",
      outcome,
      detail: detail.slice(0, 240),
      ...extra,
    }) + "\n",
    "utf8",
  );
}

interface StewardSpec {
  name: string;
  trigger: unknown;
  project: string;
  task: string;
  // Added to the task on Mondays (a steward whose weekly run is the daily run plus more).
  mondayTask?: string;
}

const SCRATCH_PROJECT = path.join(os.homedir(), ".t3/scratch");

// One durable T3 thread per steward: its id is kept here so each day's run continues the same thread and the thread is the steward's history.
function stewardThreadsPath(): string {
  return (
    process.env.STEWARD_THREADS_PATH ||
    path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops", "steward-threads.json")
  );
}

function readStewardThreads(): Record<string, string> {
  const file = stewardThreadsPath();
  if (!fs.existsSync(file)) return {};
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  } catch (err) {
    appendWorkflowLog("stewards", "threads-file-corrupt", String((err as Error).message ?? err));
    return {};
  }
}

// Write to a temp file in the same folder, then rename it over the real one: a reader never sees half a file.
function saveStewardThread(name: string, threadId: string): void {
  const file = stewardThreadsPath();
  const next = { ...readStewardThreads(), [name]: threadId };
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, file);
}

const REPLY_RULE = "Reply HEALTHY if there is nothing to report, otherwise report only what needs Michael, with exact names and sources.";

const STEWARDS: StewardSpec[] = [
  {
    name: "steward-x-list",
    trigger: daily("06:00"),
    project: SCRATCH_PROJECT,
    task:
      "Daily scan of Michael's X list for blocklist and bot-phrase candidates: accounts and posts of the last 24 hours that look like bots, spam or engagement bait (repeated stock phrases, reply-guy templates, crypto or giveaway pitches), each with its link and one line on why. " +
      "Read-only: never post, like, follow, block, mute or message; Michael decides what goes on the blocklist. If you cannot reach the list, say so in one line. " +
      "Reply NONE if there are no candidates.",
  },
  {
    name: "steward-token-efficiency",
    trigger: daily("08:00"),
    project: SCRATCH_PROJECT,
    task:
      "Audit Claude and model token use and the weekly limit burn rate. Run `session-cost` (list-price $/day per seat, last 7 days against the 7 before; `session-cost --refresh` first if the last hour matters) and read ~/.local/state/token-efficiency/log.jsonl. " +
      "Report ONLY a seat or model whose spend jumped against the prior window, a cache-read or cache-write ratio that fell, or a weekly-limit burn rate that would use the limit up before the week ends, with the numbers and the seat. " +
      "Read-only: change nothing. Reply HEALTHY if the burn rate is on track and nothing jumped.",
  },
  {
    name: "steward-retro",
    trigger: daily("17:30"),
    project: SCRATCH_PROJECT,
    task:
      "Daily retro of today's agent work: find recurring mistakes and friction (the same correction twice, repeated review findings, failed or stalled runs) " +
      "from ~/.local/state/agent-ops/*.jsonl and today's session records. Read-only: change nothing. Name each pattern with evidence and a suggested fix; otherwise reply NONE.",
    mondayTask:
      "It is Monday: also do the weekly retro over the last 7 days, and say which patterns repeat across days, not only today's.",
  },
  {
    name: "steward-board-grooming",
    trigger: daily("07:00"),
    project: SCRATCH_PROJECT,
    task:
      "Daily board hygiene on GitHub and Plane: stale PRs and issues, items with no owner or no next step, and drift between a PR and its issue. " +
      `Read-only: change nothing. List each item with its link. ${REPLY_RULE}`,
  },
];

for (const spec of STEWARDS) {
  workflow(
    spec.name,
    {
      version: 1,
      payload: Schema.Struct({}),
      returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
      triggers: [spec.trigger],
    },
    Effect.fn(function* () {
      const gate = yield* step(
        "check-approval",
        { returns: Schema.Struct({ enabled: Schema.Boolean }) },
        Effect.gen(function* () {
          const enabled = isScheduleEnabled(spec.name);
          if (!enabled) appendWorkflowLog(spec.name, "skipped-disabled", `not enabled for host ${stewardHostname()}`);
          return { enabled };
        }),
      );
      if (!gate.enabled) {
        return { outcome: "skipped-disabled", summary: "Disabled in schedule-approvals.yaml" };
      }

      // The scout seat's model comes from seats/models.json, and the steward's saved thread from steward-threads.json, both read in one journaled step.
      // A missing or invalid seats/models.json ends this run only; the other workflows in this file are not affected.
      const loaded = yield* step(
        "load-steward-thread",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, scoutJson: Schema.String, label: Schema.String, threadId: Schema.String, monday: Schema.Boolean }) },
        Effect.gen(function* () {
          try {
            const scout = loadSeatModels().scout;
            const rawId = readStewardThreads()[spec.name];
            const threadId = typeof rawId === "string" ? rawId.trim() : "";
            return { ok: true, detail: "", scoutJson: JSON.stringify(modelOf(scout)), label: scout.label, threadId, monday: new Date().getDay() === 1 };
          } catch (err) {
            const detail = String((err as Error).message ?? err).slice(0, 240);
            appendWorkflowLog(spec.name, "config-failed", detail);
            return { ok: false, detail, scoutJson: "", label: "", threadId: "", monday: false };
          }
        }),
      );
      if (!loaded.ok) {
        return { outcome: "config-failed", summary: loaded.detail };
      }
      const scoutModel = JSON.parse(loaded.scoutJson);
      const brief = `Seat: Scout — ${loaded.label}\n${spec.task}${loaded.monday && spec.mondayTask ? ` ${spec.mondayTask}` : ""}`;
      const fresh = { project: spec.project, model: scoutModel, title: spec.name, brief, timeout: "10 minutes" };

      // Continue the saved thread.
      // - If the turn failed on a live thread (`reused.thread` is attached, e.g. 10-minute timeout or transient provider error),
      //   keep the saved threadId, log `turn-failed`, and stop without spawning a second thread.
      // - Only when the thread itself could not be started (`!reused.thread`, e.g. deleted thread) fall back to `run-steward-new-thread`.
      let res: { value?: unknown; thread?: { threadId?: string } } | undefined;
      if (loaded.threadId) {
        const reused = yield* agent.try("run-steward", { thread: { threadId: loaded.threadId }, brief, timeout: "10 minutes" });
        if (reused.outcome === "done") {
          res = reused;
        } else if (reused.thread?.threadId) {
          const reason = String(reused.reason ?? "turn failed");
          yield* step(
            "log-turn-failed",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              appendWorkflowLog(spec.name, "turn-failed", reason);
              return { ok: true };
            }),
          );
          return { outcome: "failed", summary: reason.slice(0, 500) };
        } else {
          yield* step(
            "log-thread-lost",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              appendWorkflowLog(spec.name, "thread-reuse-failed", reused.reason);
              return { ok: true };
            }),
          );
        }
      }
      if (!res) {
        res = yield* agent(loaded.threadId ? "run-steward-new-thread" : "run-steward", fresh);
      }

      const threadId = String(res?.thread?.threadId ?? "");
      yield* step(
        "save-steward-thread",
        { returns: Schema.Struct({ saved: Schema.Boolean }) },
        Effect.gen(function* () {
          if (!threadId || threadId === loaded.threadId) return { saved: false };
          saveStewardThread(spec.name, threadId);
          return { saved: true };
        }),
      );

      const reply = String(res?.value ?? "").trim();
      const needsAttention = reply.length > 0 && !/^(HEALTHY|NONE)\b/i.test(reply);
      if (!needsAttention) {
        yield* step(
          "log-result",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "healthy", reply);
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
          appendWorkflowLog(spec.name, "flagged", reply);
          return { ok: true };
        }),
      );
      const flagOpt = yield* ask("steward-flag", {
        title: `${spec.name}: ${reply.slice(0, 140)}`,
        timeout: "4 hours",
        choices: [
          { value: "ack", description: "Acknowledge" },
          { value: "investigate", description: "Needs follow-up", requireReason: true },
        ],
      });
      if (Option.isNone(flagOpt)) {
        yield* step(
          "log-flag-timeout",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog(spec.name, "flag-timeout", "no answer to steward-flag within 4 hours");
            return { ok: true };
          }),
        );
        return { outcome: "flag-timeout", summary: reply.slice(0, 500) };
      }
      const choice = String(flagOpt.value.choice ?? "");
      yield* step(
        "log-flag-answer",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog(spec.name, `flag-answered:${choice}`, String(flagOpt.value.reason ?? flagOpt.value.note ?? ""));
          return { ok: true };
        }),
      );
      return { outcome: "flagged", summary: reply.slice(0, 500) };
    }),
  );
}


// ---- watchdog-hourly: crash-aware, deterministic scan first, cheap semantic triage only when something fired (F1.3) ----

// One hour, plus two minutes of overlap: the hourly trigger drifts by seconds, and a failure logged in the gap between two scans must not be missed.
const WATCHDOG_WINDOW_MS = 3_600_000 + 120_000;
const AGENT_CHECK_ERROR_THRESHOLD = 5;
const MAX_TRACE_FILES = 20; // server.trace.ndjson plus rotated siblings .1 ... .20; T3 rotates every 10-13 minutes, so the 62-minute window spans several files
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
  traceErrors: number;
  details: string[];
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
  };
}

// The number that decides between "healthy" and an alert. It is the only place that decides it.
function candidateCountOf(c: Candidates): number {
  return (c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? c.agentCheckErrors : 0) + c.workflowFailures + c.crashedRuns + c.traceErrors;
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
function runCommand(bin: string, args: string[], opts: { timeout: number; input?: string }): Promise<string> {
  return new Promise((resolve, reject) => {
    const child = execFile(bin, args, { timeout: opts.timeout, encoding: "utf8", maxBuffer: 8 * 1024 * 1024 }, (err, stdout) => {
      if (err) reject(err);
      else resolve(String(stdout));
    });
    child.stdin?.on("error", () => {}); // a command that exits before reading its input is reported by its exit code
    child.stdin?.end(opts.input ?? "");
  });
}

// Which T3 workflow runs are waiting on the owner. `--json` gives an array of runs; the plain-text form ("<id> <status> <name>") is kept for tests and old servers.
// "paused" and "failed" count. "waiting" does not: a run waiting on an unanswered watchdog alert would otherwise raise a new alert every hour and the alerts would pile up.
function parseRunList(text: string): string[] {
  const rows: Array<{ id: string; status: string; name: string }> = [];
  const trimmed = text.trim();
  if (trimmed.startsWith("[")) {
    const parsed = JSON.parse(trimmed);
    if (!Array.isArray(parsed)) throw new Error("`t3 workflow list --json` did not return an array");
    for (const run of parsed) {
      if (!run || typeof run !== "object") continue;
      rows.push({ id: String(run.id ?? run.runId ?? ""), status: String(run.status ?? ""), name: String(run.workflow ?? run.name ?? "?") });
    }
  } else if (trimmed && trimmed.startsWith("{")) {
    throw new Error("`t3 workflow list --json` did not return an array");
  } else {
    for (const line of text.split("\n")) {
      const [id, status, name] = line.trim().split(/\s+/);
      if (id) rows.push({ id, status: status ?? "", name: name ?? "?" });
    }
  }
  return rows.filter((r) => r.id && (r.status === "paused" || r.status === "failed")).map((r) => `run ${r.name} ${r.id.slice(0, 8)} is ${r.status}`);
}

// A JSONL row's time in ms, or NaN.
function rowTime(row: Record<string, unknown>): number {
  return Date.parse(String(row.utc ?? ""));
}

function scanJsonl(file: string, cutoff: number, isCandidate: (row: Record<string, unknown>) => boolean, describe: (row: Record<string, unknown>) => string): { count: number; details: string[] } {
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

// Scans the four sources. Nothing throws: a source that cannot be read is itself a crash of the watchdog's own check, so it counts as one (fail closed).
async function scanCandidates(now: number): Promise<Candidates> {
  const p = watchdogPaths();
  const cutoff = now - WATCHDOG_WINDOW_MS;
  const found: Candidates = { agentCheckErrors: 0, workflowFailures: 0, crashedRuns: 0, traceErrors: 0, details: [] };
  const crash = (what: string, err: unknown) => {
    found.crashedRuns += 1;
    found.details.push(`${what}: ${String((err as Error).message ?? err).split("\n")[0]}`);
  };

  // 1. agent-check errors
  try {
    if (fs.existsSync(p.agentCheckLog)) {
      const r = scanJsonl(p.agentCheckLog, cutoff, (row) => row.outcome === "error" || row.outcome === "error-let-through", (row) => `agent-check ${row.action ?? "?"} ${row.rule ?? ""} ${row.outcome}`.replace(/\s+/g, " ").trim());
      found.agentCheckErrors = r.count;
      // Below the threshold they are noise: counted and logged, not shown.
      if (r.count >= AGENT_CHECK_ERROR_THRESHOLD) found.details.push(`${r.count} agent-check errors, e.g. ${r.details[0]}`);
    }
  } catch (err) {
    crash("cannot read agent-check.jsonl", err);
  }

  // 2. failures the workflows logged themselves
  try {
    if (fs.existsSync(LOG_PATH)) {
      const r = scanJsonl(
        LOG_PATH,
        cutoff,
        (row) => typeof row.outcome === "string" && isWorkflowFailureOutcome(row.outcome),
        (row) => `${row.workflow ?? "?"} ${row.stage ? row.stage + " " : ""}${row.outcome}`,
      );
      found.workflowFailures = r.count;
      found.details.push(...r.details);
    }
  } catch (err) {
    crash("cannot read workflows.jsonl", err);
  }

  // 3. live T3 workflow runs: a paused or failed run is waiting for the owner. If the list itself cannot be had, that is a crash.
  try {
    const text = p.t3ListFile ? fs.readFileSync(p.t3ListFile, "utf8") : await runCommand(p.t3Bin, ["workflow", "list", "--json"], { timeout: 5_000 });
    for (const detail of parseRunList(text)) {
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
        found.traceErrors += 1;
        if (found.traceErrors === 1) found.details.push(`server trace: ${String((row as Record<string, unknown>).name ?? "?")}`);
      }
    }
  } catch (err) {
    crash("cannot read server.trace.ndjson", err);
  }
  return found;
}

function summarizeCandidates(c: Candidates): string {
  const parts = [
    c.agentCheckErrors >= AGENT_CHECK_ERROR_THRESHOLD ? `${c.agentCheckErrors} agent-check errors` : "",
    c.workflowFailures ? `${c.workflowFailures} workflow failures` : "",
    c.crashedRuns ? `${c.crashedRuns} paused or crashed runs` : "",
    c.traceErrors ? `${c.traceErrors} server trace errors` : "",
  ].filter(Boolean);
  return `${parts.join(", ")} in the last hour`;
}

// Asks the triage helper (a small decision-model call) what the signals mean. Any failure is a result, never a throw, and never reads as healthy.
async function runTriage(c: Candidates): Promise<{ ok: boolean; severity: string; summary: string; action: string; detail: string }> {
  const failed = (detail: string) => ({ ok: false, severity: "", summary: "", action: "", detail: detail.slice(0, 240) });
  try {
    const { triageBin } = watchdogPaths();
    const out = await runCommand(triageBin, ["triage"], { input: JSON.stringify({ ...c, details: c.details.slice(0, MAX_DETAIL_LINES) }), timeout: 30_000 });
    const verdict = JSON.parse(out);
    if (!TRIAGE_SEVERITIES.includes(verdict?.severity) || !TRIAGE_ACTIONS.includes(verdict?.recommended_action) || typeof verdict?.summary !== "string" || !verdict.summary.trim()) {
      return failed("triage returned an unusable verdict");
    }
    return { ok: true, severity: verdict.severity, summary: verdict.summary.trim(), action: verdict.recommended_action, detail: "" };
  } catch (err) {
    return failed(`triage failed: ${String((err as Error).message ?? err).split("\n")[0]}`);
  }
}

// Crash-aware hourly watchdog. Zero model calls when the deterministic scan finds nothing; the scan is always logged before anything can pause the run.
workflow(
  "watchdog-hourly",
  {
    version: 1,
    payload: Schema.Struct({}),
    returns: Schema.Struct({ outcome: Schema.String, errorsLastHour: Schema.Number, candidateCount: Schema.Number, triage: Schema.String }),
    triggers: [every("1 hour")],
  },
  Effect.fn(function* () {
    const check = yield* step(
      "scan-recent-logs",
      {
        returns: Schema.Struct({
          enabled: Schema.Boolean,
          errorsLastHour: Schema.Number,
          workflowFailures: Schema.Number,
          crashedRuns: Schema.Number,
          traceErrors: Schema.Number,
          candidateCount: Schema.Number,
          details: Schema.String,
        }),
      },
      Effect.gen(function* () {
        if (!isScheduleEnabled("watchdog-hourly")) {
          appendWorkflowLog("watchdog-hourly", "skipped-disabled", `not enabled for host ${stewardHostname()}`);
          return { enabled: false, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, traceErrors: 0, candidateCount: 0, details: "" };
        }
        const found = yield* Effect.promise(() => scanCandidates(Date.now()));
        const candidateCount = candidateCountOf(found);
        // Logged here, inside the scan, so a run that later pauses or waits on a question has still left its record.
        appendWorkflowLog("watchdog-hourly", candidateCount > 0 ? "candidates" : "quiet", found.details.join("; "), {
          action: "watchdog-scan",
          agentCheckErrors: found.agentCheckErrors,
          workflowFailures: found.workflowFailures,
          crashedRuns: found.crashedRuns,
          traceErrors: found.traceErrors,
          candidateCount,
        });
        return {
          enabled: true,
          errorsLastHour: found.agentCheckErrors,
          workflowFailures: found.workflowFailures,
          crashedRuns: found.crashedRuns,
          traceErrors: found.traceErrors,
          candidateCount,
          details: found.details.join("\n"),
        };
      }),
    );

    if (!check.enabled) {
      return { outcome: "skipped-disabled", errorsLastHour: 0, candidateCount: 0, triage: "skipped" };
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
      traceErrors: check.traceErrors,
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
    const title = triage.ok
      ? `Watchdog [${triage.severity}, suggests ${triage.action}]: ${triage.summary}`
      : `Watchdog (triage unavailable): ${deterministic}`;
    const choiceOpt = yield* ask("watchdog-alert", {
      title: title.slice(0, 280),
      choices: [
        { value: "ack", description: "Acknowledge" },
        { value: "investigate", description: "Needs follow-up", requireReason: true },
        { value: "disable-all", description: "Disable all checks (`agent-check mode all off`)" },
      ],
    });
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
              await runCommand(agentCheckBin, ["mode", "all", "off"], { timeout: 5_000 });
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
