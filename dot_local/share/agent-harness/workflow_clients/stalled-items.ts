// Open items (S1): every paused T3 run is listed in ~/.local/state/agent-ops/open-items.json with its age from first sight. Its owner is told at first sight and at each ladder step,
// a pause count that rises is told at once, and at 12 hours exactly one decision card opens for Michael (key `stalled-<item key>`). The watchdog (`watchdog-hourly`, stewards.ts) runs
// `processOpenItems` once per scan. Gates and finished leads are later kinds of item on the same file and ladder (S2, S3).
//
// Pure functions first (no I/O): the ladder, the key format, the parsers and classifiers, and the message and card builders. `processOpenItems` is the one thin I/O layer, and every
// effect it needs is passed in (deps), so a test can run it with stand-ins. Written for tests/t3-workflows/ts_loader.js: imports only node:fs and node:path, every export is a plain
// `export function` (an async one returns its promise from a plain function), and the names are listed at the bottom.
//
// Shared state (exact, do not rename): open-items.json `{ version, updatedAt, items: { <key>: { kind, key, runId, workflow, detail, firstSeen, lastStep, lastStepAt, toldPauseCount, owner, carded } } }`.
// Log rows (workflows.jsonl): outer `workflow: "watchdog-hourly"`, `run`, `stage: "open-items"`, `action` (open-seen, open-told, open-carded, open-cleared, or a diagnostic), `outcome`,
// and `itemWorkflow` (the paused run's workflow name). The outer workflow is never the paused run's name, so scanMissedWakes never counts an item row as a wake of that workflow.
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import { performance } from "node:perf_hooks";

const HOUR_MS = 3_600_000;
const LADDER = { step1h: HOUR_MS, step4h: 4 * HOUR_MS, step12h: 12 * HOUR_MS, repeatAfter12h: 12 * HOUR_MS };
const ENDED_STATUSES = ["completed", "failed", "cancelled", "stopped", "skipped"];
const STEP_MAX = 64;
const DETAIL_MAX = 240;
const CARD_PREFIX = "stalled-";
const LOG_ACTIONS = ["open-seen", "open-told", "open-carded", "open-cleared"];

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

export interface CommandResult {
  code: number | null;
  stdout: string;
  stderr: string;
  timedOut?: boolean;
}

export type ShowResult = { kind: "ok"; data: any } | { kind: "not-found"; detail: string } | { kind: "error"; detail: string };

export interface PausedRun {
  id: string;
  name: string;
  pauses: number;
  detail: string;
}

export interface LogInfo {
  firstSeen: string;
  lastStep: string;
  lastStepAt: string;
  carded: boolean;
  firstSightState: "untold" | "failed" | "delivered";
}

export interface OpenDeps {
  runCmd: (bin: string, args: string[], opts: { timeout: number; input?: string }) => Promise<CommandResult>;
  sendToThread: (threadId: string, message: string) => Promise<{ ok: boolean; detail: string }>;
  readThreadId: () => { threadId: string; source: string };
  appendWorkflowRow: (row: Record<string, unknown>) => void;
  logPath: string;
  openItemsPath: string;
  t3Bin: string;
  t3PausedListFile: string;
  t3QuestionsFile: string;
  pendingAsks: () => Map<string, number>;
  openDisabled: boolean;
  // STEWARD_WATCHDOG_GATES (gateSendsOn). Optional so an older caller keeps today's behaviour, which is on. Nothing reads it yet: the gate
  // messages that it switches off are built in B3.
  gatesOn?: boolean;
}

// STEWARD_WATCHDOG_GATES, the switch for the gate messages (B3). On when unset or empty; off only when the process env or watchdog.env says
// exactly 0, the same rule as STEWARD_WATCHDOG_OPEN (watchdogCheckOff in stewards.ts). The file value is passed in, so this stays pure.
export function gateSendsOn(processValue: string | undefined, fileValue: string | undefined): boolean {
  return (processValue ?? "").trim() !== "0" && (fileValue ?? "").trim() !== "0";
}

export interface OpenResult {
  ok: boolean;
  detail: string;
  tracked: number;
  sent: number;
  carded: number;
  cleared: number;
}

// ---- the ladder: one pure function from age to step ----

export function ladderConstants(): { step1h: number; step4h: number; step12h: number; repeatAfter12h: number } {
  return { ...LADDER };
}

// `seen` under 1 h; `1h` under 4 h; `4h` under 12 h; `12h` under 24 h; then `day-N` (day-1 at 24 h, day-2 at 36 h, ...).
export function ladderStep(ageMs: number): string {
  if (ageMs < LADDER.step1h) return "seen";
  if (ageMs < LADDER.step4h) return "1h";
  if (ageMs < LADDER.step12h) return "4h";
  if (ageMs < LADDER.step12h + LADDER.repeatAfter12h) return "12h";
  return `day-${Math.floor((ageMs - LADDER.step12h) / LADDER.repeatAfter12h)}`;
}

// The order of steps. A higher rank is a later step; an unknown step is -1.
export function stepRank(step: string): number {
  if (step === "seen") return 0;
  if (step === "1h") return 1;
  if (step === "4h") return 2;
  if (step === "12h") return 3;
  const m = /^day-([1-9][0-9]*)$/.exec(String(step));
  return m ? 3 + Number(m[1]) : -1;
}

// ---- keys ----

// A step name as it appears in a key: outside [A-Za-z0-9._-] becomes "-", at most 64 characters, "paused" when nothing is left.
export function sanitizeStep(name: string): string {
  const s = String(name ?? "").replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, STEP_MAX).replace(/-+$/g, "");
  return s === "" ? "paused" : s;
}

export function pausedRunKey(runId: string, stepName: string): string {
  return `${runId}:${sanitizeStep(stepName)}`;
}

// The step part is after the last colon: a run id may hold a colon, and sanitizeStep never leaves one in a step name.
export function stepPartOfKey(key: string): string {
  const at = key.lastIndexOf(":");
  return at < 0 ? "" : key.slice(at + 1);
}

export function stalledCardKey(itemKey: string): string {
  return `${CARD_PREFIX}${itemKey}`;
}

// One line: the step, then the error line, with every break and tab turned into a space. At most 240 characters.
export function oneLineDetail(stepName: string, errorLine: string): string {
  const head = String(stepName ?? "").replace(/\s+/g, " ").trim();
  const err = String(errorLine ?? "").replace(/\s+/g, " ").trim();
  const text = err === "" ? head : `${head}: ${err}`;
  return text.slice(0, DETAIL_MAX);
}

// ---- parsers (strict JSON: anything else throws, and the caller logs a fail-soft row) ----

function parseJsonArray(text: string, what: string): any[] {
  const parsed = JSON.parse(String(text).trim());
  if (!Array.isArray(parsed)) throw new Error(`${what} did not return a JSON array`);
  return parsed;
}

export function parsePausedRuns(text: string): PausedRun[] {
  const out: PausedRun[] = [];
  for (const r of parseJsonArray(text, "t3 workflow list --json")) {
    if (!r || typeof r !== "object" || r.status !== "paused") continue;
    const id = String(r.runId ?? r.id ?? "");
    if (id === "") continue;
    const pauses = Number.isInteger(r.pauses) && r.pauses >= 0 ? r.pauses : Number.parseInt(String(r.pauses ?? "0"), 10) || 0;
    out.push({ id, name: String(r.workflow ?? r.name ?? "?"), pauses, detail: typeof r.detail === "string" ? r.detail : "" });
  }
  return out;
}

// The open decision cards that name an item: by `request.data.item`, or by a `stalled-<item>` key for cards opened before the field existed.
export function parseDecisionCards(text: string): Map<string, { runId: string; cardKey: string }> {
  const out = new Map<string, { runId: string; cardKey: string }>();
  for (const q of parseJsonArray(text, "t3 workflow questions --kind decision --json")) {
    const data = q?.request?.data ?? {};
    const cardKey = String(data.key ?? "");
    let item = typeof data.item === "string" ? data.item.trim() : "";
    if (item === "" && cardKey.startsWith(CARD_PREFIX)) item = cardKey.slice(CARD_PREFIX.length).trim();
    if (item === "") continue;
    out.set(item, { runId: String(q.runId ?? ""), cardKey });
  }
  return out;
}

// ---- II-1: rebuild what the file held, from the log rows of one key ----

// Reads every open-items row, in file order, into one entry per key. An open-cleared row resets its key. `firstSightState` is "delivered" once any owner message reached the
// owner (a first sight or a later step: a step is only sent after the first sight), "failed" when the first sight's send failed, and "untold" otherwise.
export function reconstructFromLog(rows: Array<Record<string, unknown>>): Map<string, LogInfo> {
  const out = new Map<string, LogInfo>();
  const blank = (): LogInfo => ({ firstSeen: "", lastStep: "seen", lastStepAt: "", carded: false, firstSightState: "untold" });
  for (const row of rows) {
    if (row.stage !== "open-items" || typeof row.key !== "string") continue;
    const key = row.key;
    const action = String(row.action ?? "");
    const utc = String(row.utc ?? "");
    if (action === "open-cleared") {
      out.delete(key);
      continue;
    }
    if (!LOG_ACTIONS.includes(action)) continue;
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
      const ageMs = typeof row.ageMs === "number" ? row.ageMs : 0;
      if (row.source === "ladder" || ageMs >= LADDER.step12h) {
        const step = ladderStep(Math.max(LADDER.step12h, ageMs));
        if (stepRank(step) > stepRank(e.lastStep)) {
          e.lastStep = step;
          e.lastStepAt = utc;
        }
      }
    }
  }
  for (const [key, e] of out) if (e.firstSeen === "") out.delete(key);
  return out;
}

// What the ladder says was told so far, counted from the items file alone (no log read): the owner at first sight, at 1 h and at 4 h; the Coordinator at 4 h; both at each day step.
// This is the count the reminders use. It is not a count of deliveries: a failed send and a repeat for a pause that rose are not in it. A run the Coordinator owns gets one
// message per step, all to the Coordinator, so its count is all in `coordinator`, not counted twice.
export function toldTally(item: { lastStep: string; toldPauseCount: number; owner: string }): { owner: number; coordinator: number } {
  const rank = stepRank(item.lastStep);
  const toOwner = (item.toldPauseCount > 0 ? 1 : 0) + (rank >= 1 ? 1 : 0) + (rank >= 2 ? 1 : 0) + (rank >= 4 ? rank - 3 : 0);
  const toCoordinator = (rank >= 2 ? 1 : 0) + (rank >= 4 ? rank - 3 : 0);
  if (item.owner === "coordinator") return { owner: 0, coordinator: toOwner };
  return { owner: toOwner, coordinator: toCoordinator };
}

// ---- classifiers ----

const firstLine = (text: string): string => String(text ?? "").trim().split("\n")[0].slice(0, 160);

// `t3 workflow show <id> --json`: ok (a JSON object), not-found (the run is gone), or an error (a timeout, a missing binary, any other exit or bad JSON).
export function classifyShowResult(res: CommandResult | null | undefined): ShowResult {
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
  if (res.code !== null && !res.timedOut && /was not found|not found/i.test(`${stderr}\n${stdout}`)) return { kind: "not-found", detail: firstLine(stderr || stdout) };
  if (res.timedOut) return { kind: "error", detail: "t3 workflow show timed out" };
  if (res.code === null) return { kind: "error", detail: "could not run t3" };
  return { kind: "error", detail: `t3 workflow show exit ${res.code}: ${firstLine(stderr)}` };
}

// Whether a tracked paused-run item has cleared. An error keeps it (fail closed). A missing run, an ended run or a passed step clears it.
export function isPausedItemCleared(showRes: ShowResult, stepPart: string): { cleared: boolean; keepUnchanged?: boolean; reason?: string; error?: string } {
  if (showRes.kind === "error") return { cleared: false, keepUnchanged: true, error: showRes.detail };
  if (showRes.kind === "not-found") return { cleared: true, reason: "run-missing" };
  const run = showRes.data.run ?? showRes.data;
  const steps = Array.isArray(showRes.data.steps) ? showRes.data.steps : [];
  if (String(run?.endedAt ?? "") !== "" || ENDED_STATUSES.includes(String(run?.status ?? ""))) return { cleared: true, reason: "run-ended" };
  if (steps.some((s: any) => s && sanitizeStep(String(s.name ?? "")) === stepPart && s.status === "completed")) return { cleared: true, reason: "step-completed" };
  return { cleared: false, keepUnchanged: true };
}

// The failed step of a paused run (the last step that failed or paused), its attempts, its error line, and the thread the run reports to (the `resolve-thread` step result).
export function extractPausedStep(showData: any, listDetail: string): { stepName: string; attempts: number; errorLine: string; resolveThreadId: string } {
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

// Whether `t3 workflow start decision` opened (or is already holding) a card. Failures are rejected first: exit 0 with status paused, status failed or outcome off-undelivered is not a card.
export function classifyDecisionStart(res: CommandResult | null | undefined): { ok: boolean; detail: string } {
  if (!res || res.code !== 0 || res.timedOut) return { ok: false, detail: firstLine(res?.stderr ?? "") || "t3 workflow start decision failed" };
  let obj: any;
  try {
    obj = JSON.parse(String(res.stdout ?? "").trim());
  } catch {
    return { ok: false, detail: "t3 workflow start decision did not return JSON" };
  }
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return { ok: false, detail: "t3 workflow start decision did not return a JSON object" };
  const run = obj.run ?? obj;
  const status = String(run.status ?? "");
  const outcome = String(run.result?.outcome ?? "");
  if (status === "paused" || status === "failed" || outcome === "off-undelivered") return { ok: false, detail: `decision run ${status || outcome}` };
  const accepted = outcome === "off" || ((status === "running" || status === "waiting") && !run.endedAt) || ["completed", "cancelled", "stopped", "skipped"].includes(status);
  return accepted ? { ok: true, detail: "" } : { ok: false, detail: `decision run status ${status || "unknown"}` };
}

// ---- messages and the card (pure builders) ----

const hours = (ms: number): string => `${Math.floor(ms / HOUR_MS)} h ${Math.floor((ms % HOUR_MS) / 60_000)} min`;
const times = (n: number): string => (n === 1 ? "time" : "times");

function commandLines(runId: string): string {
  return `  t3 workflow resume ${runId}\n  t3 workflow cancel ${runId}`;
}

// The first message: the run, the step, the attempts, the pause count, the error line, and the two commands that clear it.
export function firstSightMessage(item: { workflow: string | null; runId: string | null; key: string; detail: string }, attempts: number, pauses: number, pausedAgain: boolean, step: string): string {
  const runId = item.runId ?? "";
  const head = pausedAgain ? `Your paused run paused again (pause ${pauses}).` : "Your run is paused.";
  return [
    head,
    `Run: ${item.workflow ?? "?"} ${runId}`,
    `Step: ${step}`,
    `Attempts: ${attempts}`,
    `Error: ${item.detail}`,
    "Resume it, cancel it, or say in one line why neither. Do not wait for the Coordinator:",
    commandLines(runId),
  ].join("\n");
}

// The repeat message at a ladder step, or with a pause that rose. The Coordinator copy carries the item key to paste into a card.
export function reminderMessage(
  item: { workflow: string | null; runId: string | null; key: string; detail: string; owner: string },
  step: string,
  ageMs: number,
  tally: { owner: number; coordinator: number },
  opts: { forCoordinator: boolean; pauseRose?: { attempts: number; pauses: number; errorLine: string } },
): string {
  const runId = item.runId ?? "";
  const lines = [
    `Still open at ${step}: ${item.workflow ?? "?"} ${runId} has been paused for ${hours(ageMs)}. Told so far (first sight and ladder steps): the owner ${tally.owner} ${times(tally.owner)}, the Coordinator ${tally.coordinator} ${times(tally.coordinator)}.`,
  ];
  if (opts.pauseRose) {
    lines.push(`It paused again (pause ${opts.pauseRose.pauses}, attempts ${opts.pauseRose.attempts}). Error: ${opts.pauseRose.errorLine}`);
  } else {
    lines.push(`Error: ${item.detail}`);
  }
  lines.push("What clears it: resume it, cancel it, or say why neither in one line:", commandLines(runId));
  if (opts.forCoordinator) {
    lines.push(item.owner === "coordinator" ? "This run has no lead thread, so you are its owner." : "The owner has been told.");
    lines.push(`Item: ${item.key} (paste this key into the card if you open one by hand: "item":"${item.key}").`);
  }
  return lines.join("\n");
}

// The card's count line, in plain words: the lead thread by its title, the Coordinator by name. No thread ids. A run the Coordinator owns is one total, since the items file
// does not say which thread got each message.
function toldLine(item: { owner: string }, counts: { owner: number; coordinator: number }, ownerTitle: string): string {
  if (item.owner === "coordinator") {
    const total = counts.owner + counts.coordinator;
    return `Told so far: ${total} ${times(total)} in all. No lead thread is open, so the Coordinator is the owner now; earlier messages may have gone to the lead thread.`;
  }
  const lead = ownerTitle === "" ? "the lead thread" : `the lead thread "${ownerTitle}"`;
  return `Told so far: ${lead} ${counts.owner} ${times(counts.owner)}, the Coordinator ${counts.coordinator} ${times(counts.coordinator)}.`;
}

// A card's "since": the first sight in UTC, to the minute, in words a reader scans (2026-12-09 12:00 UTC).
const sinceText = (iso: string): string => {
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? `${new Date(ms).toISOString().slice(0, 16).replace("T", " ")} UTC` : iso;
};

// The card for Michael: what is stopped, since when, who was told and how often, and the choices. Resume once more, cancel, or other (needs a reason; decision.ts adds it).
// No "leave it" of its own: decision.ts adds "dismissed" to every card. The "how often" is the ladder in the items file, read from the item alone (the log is not read at card time), so it counts what the ladder sent, not each delivery.
// `ownerTitle` is the lead thread's title ("" when it has none, or the Coordinator owns the run). `replyThreadId` is the machine field decision.ts answers to: the owner's thread,
// or the Coordinator's when the Coordinator owns the run, or "" when no Coordinator thread is known. An empty one is said on the card: the answer stays in decision-answer list.
export function stalledCardPayload(
  item: { workflow: string | null; runId: string | null; key: string; detail: string; firstSeen: string; owner: string },
  ageMs: number,
  counts: { owner: number; coordinator: number },
  pauses: number,
  ownerTitle: string,
  replyThreadId: string,
): { key: string; item: string; decision: string; recommendation: string; choices: Array<{ value: string; description: string }>; replyThreadId: string; urgent: boolean } {
  return {
    key: stalledCardKey(item.key),
    item: item.key,
    decision: `Paused run ${item.workflow ?? "?"} ${item.runId ?? ""} is stopped at ${item.detail}. Since ${sinceText(item.firstSeen)} (${hours(ageMs)} ago), it has paused ${pauses} ${times(pauses)}. ${toldLine(item, counts, ownerTitle)}`,
    recommendation:
      replyThreadId === ""
        ? "Resume it once more, or cancel it. No Coordinator thread is known, so the answer is not sent to any thread: it stays in decision-answer list."
        : "Resume it once more, or cancel it. The answer goes to the thread the run is reported to (the Coordinator when no owner is known).",
    choices: [
      { value: "resume", description: "Resume the run once more" },
      { value: "cancel", description: "Cancel the run" },
    ],
    replyThreadId,
    urgent: false,
  };
}

// ---- the thin I/O layer ----

// Which thread is told about a run. A clear answer is an owner: the run's `resolve-thread` thread when that is open, or "coordinator" when there is no
// such thread, it is the Coordinator's own, it is settled, archived or deleted, or `t3 thread show` says it is gone. Any other answer (a timeout, a null
// code, another non-zero exit, bad JSON, or no thread object) is an error: the caller keeps the item's owner and sends nothing for it this scan.
// `title` is the owner thread's title, for the card's words ("" when the thread has none, or it is the Coordinator's own).
export type OwnerLookup = { kind: "owner"; owner: string; title: string } | { kind: "error"; detail: string };
const THREAD_GONE = /no longer available|not found/i;

function ownerOf(resolveThreadId: string, coordinatorThreadId: string, deps: Pick<OpenDeps, "runCmd" | "t3Bin">): Promise<OwnerLookup> {
  return (async (): Promise<OwnerLookup> => {
    const bare = (id: string) => id.trim().replace(/^mcp:/, "");
    if (resolveThreadId === "" || (coordinatorThreadId !== "" && bare(resolveThreadId) === bare(coordinatorThreadId))) return { kind: "owner", owner: "coordinator", title: "" };
    let res: CommandResult;
    try {
      res = await deps.runCmd(deps.t3Bin, ["thread", "show", resolveThreadId, "--messages", "0", "--json"], { timeout: 5000 });
    } catch (err) {
      return { kind: "error", detail: firstLine(String((err as Error).message ?? err)) };
    }
    if (res.timedOut) return { kind: "error", detail: "t3 thread show timed out" };
    if (res.code === null) return { kind: "error", detail: "could not run t3 thread show" };
    if (res.code !== 0) {
      // The gone-thread text is on stderr ("Thread <id> is no longer available."); a transient failure has other text, and is an error.
      if (THREAD_GONE.test(`${res.stderr ?? ""}\n${res.stdout ?? ""}`)) return { kind: "owner", owner: "coordinator", title: "" };
      return { kind: "error", detail: `t3 thread show exit ${res.code}: ${firstLine(res.stderr)}` };
    }
    let thread: any;
    try {
      const data = JSON.parse(String(res.stdout).trim());
      thread = data && typeof data === "object" && data.thread && typeof data.thread === "object" ? data.thread : null;
    } catch {
      return { kind: "error", detail: "t3 thread show did not return JSON" };
    }
    if (!thread) return { kind: "error", detail: "t3 thread show returned no thread" };
    if (thread.settled === true || thread.settledAt || thread.archived === true || thread.archivedAt || thread.deletedAt) return { kind: "owner", owner: "coordinator", title: "" };
    return { kind: "owner", owner: resolveThreadId, title: String(thread.title ?? "").replace(/\s+/g, " ").trim() };
  })();
}

// The open-item rows of one key, from the whole log (no size cap: a first-sight row can be weeks back). The fast filters are plain substring tests before any JSON parse.
function readKeyRows(file: string, key: string): Array<Record<string, unknown>> {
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

function readItems(file: string): { items: Record<string, OpenItem> } {
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (raw && typeof raw === "object" && raw.items && typeof raw.items === "object" && !Array.isArray(raw.items)) return { items: raw.items as Record<string, OpenItem> };
  } catch {
    // no file, or a damaged one: the log rebuilds what it held
  }
  return { items: {} };
}

function writeItems(file: string, nowIso: string, items: Record<string, OpenItem>): void {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify({ version: 1, updatedAt: nowIso, items }, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, file);
}

// One row in the workflow log, under the watchdog's envelope. A log that cannot be written never changes the scan.
function openRow(deps: Pick<OpenDeps, "appendWorkflowRow">, action: string, outcome: string, extra: Record<string, unknown> = {}): void {
  try {
    deps.appendWorkflowRow({ workflow: "watchdog-hourly", run: "watchdog-hourly", stage: "open-items", action, outcome, ...extra });
  } catch {
    // a log that cannot be written never changes the scan
  }
}

// The lock beside open-items.json. Two scans can overlap: a manual start and the 10-minute tick are separate T3 runs, and watchdog-hourly has no concurrency or singleton
// option (stewards.ts). Proof on an isolated t3 serve, 2026-12-10 06:56 UTC: two `overlap-probe` runs (keys ov-a and ov-b) were both `running` at 06:56:20. Run ov-a's `hold`
// step had started at 06:56:15.2, and run ov-b started at 06:56:15.6 while ov-a was still holding. The lock holds the time it was taken; a lock older than LOCK_STALE_MS is
// from a scan that died, and is taken over. There is no process check: the T3 server is one long-lived process, so a PID would say nothing about a scan.
const LOCK_STALE_MS = 120_000;
function lockAgeMs(lockPath: string, nowMs: number): number {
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
// Takes the lock. Returns the stamp it wrote (this scan's own utc), or null when a fresh lock is held by another scan. A stale lock is removed once and taken again.
function takeLock(lockPath: string, nowMs: number): string | null {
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
      if (lockAgeMs(lockPath, nowMs) <= LOCK_STALE_MS) return null;
      fs.rmSync(lockPath, { force: true });
    }
  }
  return null;
}

// Removes the lock only while it still holds this scan's stamp. A scan that runs past LOCK_STALE_MS can be taken over by a second scan; the first scan must not remove the
// second scan's lock when it ends.
function releaseLock(lockPath: string, stamp: string): void {
  try {
    const held = JSON.parse(fs.readFileSync(lockPath, "utf8"));
    if (held && held.utc === stamp) fs.rmSync(lockPath, { force: true });
  } catch {
    // no lock, or one that cannot be read: nothing of this scan's is left to remove
  }
}

// One scan of the open items, one at a time (processOpenItems takes the lock). Never throws: every failure is a log row and a result (the watchdog step must not pause).
function scanItems(now: number, deps: OpenDeps): Promise<OpenResult> {
  return (async (): Promise<OpenResult> => {
    const nowIso = new Date(now).toISOString();
    const result: OpenResult = { ok: true, detail: "", tracked: 0, sent: 0, carded: 0, cleared: 0 };
    // Every row of this scan carries the scan's time: a first-sight row's utc is the firstSeen that II-1 recovery rebuilds, so it cannot be the writer's clock.
    const log = (action: string, outcome: string, extra: Record<string, unknown> = {}) => openRow(deps, action, outcome, { utc: nowIso, ...extra });
    try {
      const { items } = readItems(deps.openItemsPath);
      // Entries of other kinds (gates, finished leads: later steps) are kept as they are.
      const others: Record<string, OpenItem> = {};
      const mine: Record<string, OpenItem> = {};
      for (const [k, v] of Object.entries(items)) (v && v.kind === "paused-run" ? (mine[k] = v) : (others[k] = v));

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
        log("open-list-error", "skipped-transient", { detail: firstLine(String((err as Error).message ?? err)) });
        result.ok = false;
        result.detail = "paused list unavailable";
        return result;
      }
      let paused: PausedRun[];
      try {
        paused = parsePausedRuns(pausedText);
      } catch (err) {
        log("open-list-error", "skipped-transient", { detail: firstLine(String((err as Error).message ?? err)) });
        result.ok = false;
        result.detail = "paused list is not JSON";
        return result;
      }
      // A run waiting on an unanswered wrapper question is a gate (S2), not a paused run: it is left out here, as the watchdog always did.
      const pending = deps.pendingAsks();
      paused = paused.filter((r) => (pending.get(`${r.name}|${r.detail}`) ?? 0) <= 0);

      // Nothing paused and nothing tracked: a healthy tick writes nothing and asks nothing more.
      if (paused.length === 0 && Object.keys(mine).length === 0) return result;

      // 2. open decision cards that name an item (a file seam for tests, else the CLI). A failed or timed-out call is a fail-soft row, as the list is: its empty stdout is never read as "no cards".
      let cards: Map<string, { runId: string; cardKey: string }>;
      try {
        let text = "";
        if (deps.t3QuestionsFile !== "") text = fs.readFileSync(deps.t3QuestionsFile, "utf8");
        else {
          const res = await deps.runCmd(deps.t3Bin, ["workflow", "questions", "--kind", "decision", "--json"], { timeout: 5000 });
          if (res.code !== 0 || res.timedOut) throw new Error(`t3 workflow questions exit ${res.code}${res.timedOut ? " (timed out)" : `: ${firstLine(res.stderr)}`}`);
          text = res.stdout;
        }
        cards = parseDecisionCards(text);
      } catch (err) {
        log("open-questions-error", "skipped-transient", { detail: firstLine(String((err as Error).message ?? err)) });
        result.ok = false;
        result.detail = "cards unavailable";
        return result;
      }

      const coordinatorThreadId = deps.readThreadId().threadId;

      // 3. inspect every paused run first: its key, its failed step and its owner.
      const showCache = new Map<string, ShowResult>();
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
        // A run still paused, at a step other than this key's, has moved on: its new step is a new key with its own first sight, so this one is cleared.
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

      // 5. each live paused run: state, ladder, notices, card.
      for (const entry of live) {
        try {
        const { run, key, attempts, errorLine, resolveThreadId } = entry;
        const looked = await ownerOf(resolveThreadId, coordinatorThreadId, deps);
        const detail = oneLineDetail(entry.stepName, errorLine);
        let item = mine[key];
        // A lookup error keeps the item's owner. A new item (no owner yet) takes the raw resolve-thread id, is created so its clock starts now, and is not sent to
        // this scan: the next clean lookup sets the owner, and first sight then goes out (toldPauseCount is still 0).
        const owner = looked.kind === "owner" ? looked.owner : item?.owner ?? resolveThreadId;
        if (looked.kind === "error") log("open-owner-error", "skipped-transient", { key, kind: "paused-run", runId: run.id, itemWorkflow: run.name, owner, detail: looked.detail });
        if (item) {
          item.detail = detail;
          if (looked.kind === "owner") item.owner = owner;
        } else {
          // The items file has no entry for this run: the one place the log is read (II-1), for this key only.
          const info = reconstructFromLog(readKeyRows(deps.logPath, key)).get(key);
          if (info && info.firstSeen !== "") {
            // II-1: the file was lost; the log gives the first sight, the last step and the card mark, and this pause count counts as told.
            item = { kind: "paused-run", key, runId: run.id, workflow: run.name, detail, firstSeen: info.firstSeen, lastStep: info.lastStep, lastStepAt: info.lastStepAt || info.firstSeen, toldPauseCount: info.firstSightState === "delivered" ? Math.max(1, run.pauses) : 0, owner, carded: info.carded };
          } else {
            item = { kind: "paused-run", key, runId: run.id, workflow: run.name, detail, firstSeen: nowIso, lastStep: "seen", lastStepAt: nowIso, toldPauseCount: 0, owner, carded: false };
            log("open-seen", "seen", { key, kind: "paused-run", runId: run.id, itemWorkflow: run.name, owner, ageMs: 0 });
          }
          mine[key] = item;
        }
        // An owner that could not be looked up: nothing is sent or carded for this item this scan.
        if (looked.kind === "error") continue;
        const ageMs = Math.max(0, now - Date.parse(item.firstSeen));
        const currentStep = ladderStep(ageMs);

        // A card naming this item is open: nothing is sent about it, and steps that pass meanwhile count as sent.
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
        // The switch: STEWARD_WATCHDOG_OPEN=0 sends nothing and opens nothing; the list and the rows go on, and first sight stays untold for when it is switched back on.
        if (deps.openDisabled) continue;

        const needsFirstSight = item.toldPauseCount === 0 && item.lastStep === "seen";
        const stepAdvanced = stepRank(currentStep) > stepRank(item.lastStep);
        const pauseRose = !needsFirstSight && run.pauses > item.toldPauseCount;

        // Sends one message to each target (one per thread: an owner that is the Coordinator is one target). Logs the delivered recipients and the failed ones on separate rows.
        // An empty Coordinator thread id is never sent to: it is a failed target with its reason, and the scan goes on.
        const isOwner = (role: string): boolean => role === "owner" || item.owner === "coordinator";
        // The recipient's role is "coordinator" for the Coordinator's copy, and for any copy to a run the Coordinator owns (one target, the Coordinator's copy with its Item line).
        const roleOf = (t: { role: string }): "owner" | "coordinator" => (t.role === "coordinator" || item.owner === "coordinator" ? "coordinator" : "owner");
        const deliver = async (targets: Array<{ role: string; threadId: string }>, build: (forCoordinator: boolean) => string, reason: string, step: string): Promise<{ delivered: string[]; ownerDelivered: boolean }> => {
          const delivered: string[] = [];
          const deliveredRoles: string[] = [];
          const failed: Array<{ role: string; threadId: string; detail: string }> = [];
          let ownerDelivered = false;
          const unique = targets.filter((t, i) => targets.findIndex((u) => u.threadId === t.threadId) === i);
          for (const t of unique) {
            const role = roleOf(t);
            if (t.threadId === "") {
              failed.push({ role, threadId: "", detail: "no Coordinator thread id" });
              continue;
            }
            const res = await deps.sendToThread(t.threadId, build(role === "coordinator"));
            if (res.ok) {
              delivered.push(t.threadId);
              deliveredRoles.push(role);
              if (isOwner(t.role)) ownerDelivered = true;
            } else failed.push({ role, threadId: t.threadId, detail: res.detail });
          }
          if (delivered.length > 0) log("open-told", "told", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, step, to: delivered, toRoles: deliveredRoles, reason, ageMs, delivered: true, pauses: run.pauses });
          if (failed.length > 0) log("open-told", "delivery-error", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, step, to: [], failedTo: failed, reason, ageMs, delivered: false });
          if (delivered.length > 0) result.sent += 1;
          return { delivered, ownerDelivered };
        };
        const ownerTarget = { role: "owner", threadId: item.owner === "coordinator" ? coordinatorThreadId : item.owner };
        const coordinatorTarget = { role: "coordinator", threadId: coordinatorThreadId };

        if (stepRank(currentStep) >= stepRank("12h") && !item.carded) {
          // Branch 1: the 12 h card, opened once. A failed start is retried next scan. Its counts are the ladder in the items file (no log read at card time).
          const payload = stalledCardPayload(item, ageMs, toldTally(item), run.pauses, looked.kind === "owner" ? looked.title : "", item.owner === "coordinator" ? coordinatorThreadId : item.owner);
          const started = classifyDecisionStart(await deps.runCmd(deps.t3Bin, ["workflow", "start", "decision", "--key", stalledCardKey(key), "--json", "--input", JSON.stringify(payload)], { timeout: 15000 }));
          if (started.ok) {
            item.carded = true;
            item.lastStep = currentStep;
            item.lastStepAt = nowIso;
            item.toldPauseCount = Math.max(item.toldPauseCount, run.pauses);
            result.carded += 1;
            log("open-carded", "carded", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, source: "ladder", cardKey: stalledCardKey(key), ageMs });
          } else {
            log("open-card-error", "retry-next-scan", { key, kind: "paused-run", runId: item.runId, itemWorkflow: item.workflow, detail: started.detail, ageMs });
          }
        } else if (needsFirstSight && currentStep === "seen") {
          // Branch 2: first sight, to the owner only.
          const sent = await deliver([ownerTarget], () => firstSightMessage(item, attempts, run.pauses, false, entry.stepName), "first-sight", "seen");
          if (sent.ownerDelivered) {
            item.toldPauseCount = Math.max(1, run.pauses);
            item.lastStepAt = nowIso;
          }
        } else if (stepAdvanced) {
          // Branch 3: a ladder step. 1 h to the owner; 4 h, 12 h (card closed) and day-N to the owner and the Coordinator. A pause that rose in the same scan is in the same message.
          const targets = stepRank(currentStep) === 1 ? [ownerTarget] : [ownerTarget, coordinatorTarget];
          const tally = toldTally(item);
          const pauseRose2 = pauseRose ? { attempts, pauses: run.pauses, errorLine } : undefined;
          const sent = await deliver(targets, (forCoordinator) => reminderMessage(item, currentStep, ageMs, tally, { forCoordinator, pauseRose: pauseRose2 }), pauseRose ? "ladder+pause-count-rose" : "ladder", currentStep);
          // The step counts as sent only once the owner has it. When the owner's copy fails, the step is sent again next scan (the Coordinator's copy repeats, and that is the price).
          if (sent.ownerDelivered) {
            item.lastStep = currentStep;
            item.lastStepAt = nowIso;
            item.toldPauseCount = Math.max(item.toldPauseCount, run.pauses);
          }
        } else if (pauseRose) {
          // Branch 4: the pause count rose, with no ladder step: the owner is told at once.
          const sent = await deliver([ownerTarget], () => firstSightMessage(item, attempts, run.pauses, true, entry.stepName), "pause-count-rose", item.lastStep);
          if (sent.ownerDelivered) {
            item.toldPauseCount = run.pauses;
            item.lastStepAt = nowIso;
          }
        }
        } catch (err) {
          // one run's failure does not stop the others; its file entry is kept as it was before this scan
          log("open-entry-error", "skipped-transient", { key: entry.key, runId: entry.run.id, detail: firstLine(String((err as Error).message ?? err)) });
        }
      }

      // 6. the file: every paused-run item, and the other kinds unchanged.
      writeItems(deps.openItemsPath, nowIso, { ...others, ...mine });
      result.tracked = Object.keys(mine).length;
      return result;
    } catch (err) {
      log("open-list-error", "skipped-transient", { detail: firstLine(String((err as Error).message ?? err)) });
      return { ok: false, detail: firstLine(String((err as Error).message ?? err)), tracked: 0, sent: 0, carded: 0, cleared: 0 };
    }
  })();
}

// The one entry point: take the lock, run one scan, release the lock. A second scan while one runs logs `open-lock-busy` and changes nothing.
export function processOpenItems(now: number, deps: OpenDeps): Promise<OpenResult> {
  return (async (): Promise<OpenResult> => {
    const lockPath = path.join(path.dirname(deps.openItemsPath), "open-items.lock");
    let stamp: string | null = null;
    try {
      stamp = takeLock(lockPath, now);
    } catch (err) {
      openRow(deps, "open-lock-error", "skipped-transient", { utc: new Date(now).toISOString(), detail: firstLine(String((err as Error).message ?? err)) });
      return { ok: false, detail: "open items lock unavailable", tracked: 0, sent: 0, carded: 0, cleared: 0 };
    }
    if (stamp === null) {
      openRow(deps, "open-lock-busy", "skipped-concurrent", { utc: new Date(now).toISOString(), detail: "another scan holds open-items.lock" });
      return { ok: true, detail: "skipped: another scan is running", tracked: 0, sent: 0, carded: 0, cleared: 0 };
    }
    const ownStamp = stamp;
    try {
      return await scanItems(now, deps);
    } finally {
      releaseLock(lockPath, ownStamp);
    }
  })();
}

export { LADDER as LADDER_MS };

// ---- gate tracking (gate mover run B, step B1): record every open gate in open-items.json; send nothing ----
// `open-items --json` lists the open gates (owner, agent, null and unknown movers). Each scan upserts them into open-items.json under the lock that
// processOpenItems takes, keeps every other entry as it is, and deletes a gate that left the list (row open-cleared). Exit 2 (mover table missing)
// still prints a valid list: the gates are tracked with mover "unknown" and gates-table-missing is logged. Any other failure is gates-untracked.
// Every row's action equals its outcome, and no outcome ends in -failed (the watchdog counts those as failures).

const GATE_LIST_TIMEOUT_MS = 60_000;

export interface GateTrackDeps {
  runCmd: OpenDeps["runCmd"];
  t3Bin: string;
  openItemsBin: string;
  appendWorkflowRow: OpenDeps["appendWorkflowRow"];
  openItemsPath: string;
  coordinatorThreadId: string;
}

export interface GateTrackResult {
  ran: boolean;
  ok: boolean;
  trackedAt: string;
  tracked: number;
  waitingThreads: string[];
  detail: string;
}

export function trackGates(now: number, deps: GateTrackDeps): Promise<GateTrackResult> {
  return (async (): Promise<GateTrackResult> => {
    const nowIso = new Date(now).toISOString();
    const started = performance.now();
    // Every row has an id (as gate-park's rows do) and duration_ms, the real time since this tracking call began.
    const row = (action: string, extra: Record<string, unknown> = {}) =>
      openRow(deps, action, action, { id: crypto.randomBytes(16).toString("hex"), duration_ms: Math.round(performance.now() - started), utc: nowIso, ...extra });
    const failed = (reason: string): GateTrackResult => {
      row("gates-untracked", { reason });
      return { ran: true, ok: false, trackedAt: nowIso, tracked: 0, waitingThreads: [], detail: reason };
    };
    let res: CommandResult;
    try {
      res = await deps.runCmd(deps.openItemsBin, ["--json"], { timeout: GATE_LIST_TIMEOUT_MS });
    } catch (err) {
      return failed(firstLine(String((err as Error).message ?? err)));
    }
    if (res.timedOut) return failed("open-items --json timed out");
    if (res.code !== 0 && res.code !== 2) return failed(`open-items --json exit ${res.code}`);
    let listed: unknown;
    try {
      listed = JSON.parse(String(res.stdout));
    } catch {
      return failed("open-items --json printed no JSON");
    }
    if (!Array.isArray(listed)) return failed("open-items --json printed no list");
    if (res.code === 2) row("gates-table-missing", { detail: firstLine(res.stderr) });
    const gates: any[] = listed.filter((e: any) => e && typeof e === "object" && e.kind === "gate" && typeof e.key === "string" && e.key !== "");

    const lockPath = path.join(path.dirname(deps.openItemsPath), "open-items.lock");
    let stamp: string | null;
    try {
      stamp = takeLock(lockPath, now);
    } catch (err) {
      return failed(`open-items lock unavailable: ${firstLine(String((err as Error).message ?? err))}`);
    }
    if (stamp === null) return failed("open-items.lock is held by another scan");
    const ownStamp: string = stamp;
    try {
      const { items } = readItems(deps.openItemsPath);
      const next: Record<string, any> = { ...items };
      const listedKeys = new Set<string>();
      for (const g of gates) {
        const key: string = g.key;
        listedKeys.add(key);
        const old: any = items[key] && items[key].kind === "gate" ? items[key] : null;
        const folded: any[] = Array.isArray(g.folded_cards) ? g.folded_cards : [];
        const cardRunIds: string[] = folded.map((c) => c?.runId).filter((r): r is string => typeof r === "string");
        const questionThread = typeof g.thread === "string" ? g.thread : "";
        let ownerThread: string;
        let resolveThreadId: string;
        if (old) {
          ownerThread = old.ownerThread;
          resolveThreadId = typeof old.resolveThreadId === "string" ? old.resolveThreadId : questionThread;
        } else {
          // A new gate: its owner is looked up once, as a paused run's is (stalled-items.ts:638): `t3 workflow show <runId> --json`, its
          // resolve-thread step, then ownerOf. A failed show keeps the question's thread as the raw id; a failed lookup keeps the raw resolve id.
          // Either way the row says so (owner-lookup-error, not -failed).
          const runId = typeof g.runId === "string" ? g.runId : "";
          const showed = runId === "" ? { kind: "error" as const, detail: "the gate has no run id" }
            : classifyShowResult(await deps.runCmd(deps.t3Bin, ["workflow", "show", runId, "--json"], { timeout: 5000 }));
          if (showed.kind !== "ok") {
            resolveThreadId = questionThread;
            ownerThread = questionThread;
            row("owner-lookup-error", { key, gate: key, runId: g.runId ?? null, detail: showed.detail });
          } else {
            resolveThreadId = extractPausedStep(showed.data, "").resolveThreadId;
            const looked = await ownerOf(resolveThreadId, deps.coordinatorThreadId, deps);
            if (looked.kind === "owner") ownerThread = looked.owner;
            else {
              ownerThread = resolveThreadId;
              row("owner-lookup-error", { key, gate: key, runId: g.runId ?? null, detail: looked.detail });
            }
          }
        }
        for (const c of folded) {
          if (typeof c?.runId === "string" && !(old?.cardRunIds ?? []).includes(c.runId)) {
            row("gate-duplicate", { key, gate: key, item: g.item ?? key, card: c.runId, rule: c.rule ?? null });
          }
        }
        // open-items sets complete when the question is whole (a card can be opened on it). The first scan that sees it sets carded and logs open-carded.
        const complete = g.complete === true;
        const carded = old?.carded === true || complete;
        if (complete && old?.carded !== true) row("open-carded", { kind: "gate", source: "open-items", key, gate: key });
        next[key] = {
          kind: "gate", key, runId: g.runId ?? null, mover: g.mover ?? null, ownerThread,
          resolveThreadId,
          firstSeen: old ? old.firstSeen : nowIso, carded, cardRunIds,
        };
      }
      // A gate that left the list is cleared. Paused-run and other entries are not touched.
      for (const [k, v] of Object.entries(items) as Array<[string, any]>) {
        if (!v || v.kind !== "gate" || listedKeys.has(k)) continue;
        row("open-cleared", { kind: "gate", key: k, gate: k, mover: v.mover ?? null, carded: v.carded === true, ageMs: Math.max(0, now - Date.parse(v.firstSeen)) });
        delete next[k];
      }
      writeItems(deps.openItemsPath, nowIso, next);
      // Self-check: every gate of this list must now be in the file.
      const after = readItems(deps.openItemsPath).items as Record<string, any>;
      const missing = [...listedKeys].filter((k) => !(after[k] && after[k].kind === "gate"));
      for (const k of missing) row("gate-track-miss", { key: k, gate: k });
      return {
        ran: true, ok: missing.length === 0, trackedAt: nowIso, tracked: listedKeys.size, waitingThreads: [],
        detail: missing.length === 0 ? "" : `${missing.length} gate(s) missing after the write`,
      };
    } catch (err) {
      return failed(firstLine(String((err as Error).message ?? err)));
    } finally {
      releaseLock(lockPath, ownStamp);
    }
  })();
}
