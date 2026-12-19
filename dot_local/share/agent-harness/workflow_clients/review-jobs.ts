// Reads one change workflow's journal and the runs of its completed agent threads through the local T3 server.
// Built-in Node APIs only; no top-level effects. The server must be this process: its runtime descriptor must
// name this pid and the exact origin http://127.0.0.1:<port>. Each call makes one read-only session with a
// one-minute life and requires confirmed revocation before returning a read. Failures return fixed reasons: no token, message text or raw
// CLI or transport error is returned.

import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { request } from "node:http";
import { homedir } from "node:os";
import { join, resolve } from "node:path";

const CLI_TIMEOUT_MS = 25_000;
const CLI_SMALL_OUTPUT_BYTES = 65_536;
const CLI_JOURNAL_OUTPUT_BYTES = 8_388_608;
const DESCRIPTOR_MAX_CHARS = 65_536;
const MCP_REQUEST_TIMEOUT_MS = 8_000;
const MCP_REPLY_MAX_CHARS = 1_048_576;
const MCP_PROTOCOL_VERSION = "2025-11-25";
const RUN_LIMIT = 50;
const READ_SUBJECT = "mcp-client";
const READ_SCOPE = "orchestration:read";
const REVIEW_PREFIX = "diff-review-";
const REVIEWER_NAME = /^[a-z0-9-]+$/;

export type ReviewJournal = {
  run: { runId: string; workflow: "change"; status: string; result: { name: unknown; outcome: unknown } | null };
  steps: Array<Record<string, unknown>>;
  reviewers?: Roster;
};

export type ThreadRead = {
  thread: { threadId: string; runCount: number; providerInstanceId: string };
  recentRuns: Array<Record<string, unknown>>;
};

// Host-observed execution identities. A request or a prefix is never an alias
// for an executed model. Unknown models require independent verification.
export function executedFamilies() {
  return [
    { executedModel: "claude-haiku-5-5", family: "claude" },
    { executedModel: "gemini-4-neon-medium", family: "gemini" },
    { executedModel: "claude-opus-5-5", family: "claude" },
  ];
}

export type ReviewJobsResult =
  | { ok: true; familyByModel: ReturnType<typeof executedFamilies>; journal: ReviewJournal; reads: Array<{ stage: string; threadRead: ThreadRead }> }
  | { ok: false; reason: string };

type Refusal = { ok: false; reason: string };
type Roster = Array<{ name: string; instanceId: string }>;
type PlannedThread = { stage: string; threadId: string; instanceId?: string };
type PlanOk = { ok: true; journal: ReviewJournal; threads: PlannedThread[] };
type Issued = { sessionId: string; token: unknown; subject: unknown; scopes: unknown };
type McpReply = { session: string | undefined; result: Record<string, unknown> | null };

export function readReviewJobs(workflowId: string, stages: string[]): Promise<ReviewJobsResult> {
  return readJobs(workflowId, stages).catch(() => readFailure("review job read failed"));
}

async function readJobs(workflowId: string, stages: string[]): Promise<ReviewJobsResult> {
  if (!exactText(workflowId) || workflowId.startsWith("-")) return refuse("workflow id is not valid");
  if (!Array.isArray(stages) || stages.length === 0 || !stages.every(exactText) || new Set(stages).size !== stages.length) {
    return refuse("stages must be distinct, nonblank names");
  }
  const baseDir = process.env.T3CODE_HOME ? resolve(process.env.T3CODE_HOME) : join(homedir(), ".t3");
  const port = await localServerPort(baseDir);
  if (port === null) return readFailure("T3 server runtime does not belong to this workflow process");

  const journalOut = await runT3(["workflow", "show", workflowId, "--json"], baseDir, CLI_JOURNAL_OUTPUT_BYTES);
  const plan = planReviewReads(journalOut, workflowId, stages);
  if (!plan.ok) return plan;

  const issuedOut = await runT3(
    ["auth", "session", "issue", "--subject", READ_SUBJECT, "--scope", READ_SCOPE, "--ttl", "1m", "--json"],
    baseDir,
    CLI_SMALL_OUTPUT_BYTES,
  );
  const issued = parseIssued(issuedOut);
  if (!issued) return readFailure("could not issue a read session");
  const readOnly =
    issued.subject === READ_SUBJECT && Array.isArray(issued.scopes) && issued.scopes.length === 1 && issued.scopes[0] === READ_SCOPE;

  let result: ReviewJobsResult;
  let revoked = false;
  try {
    result = readOnly ? await readThreads(port, issued.token, plan) : readFailure("issued session is not read-only");
  } catch {
    result = readFailure("thread read failed");
  } finally {
    revoked = await revokeSession(baseDir, issued.sessionId);
  }
  if (!revoked) return readFailure("read session revocation not confirmed");
  return result;
}

// The port of the live server, only when the version 1 runtime descriptor names this process and 127.0.0.1.
async function localServerPort(baseDir: string): Promise<number | null> {
  let raw: string;
  try {
    raw = await readFile(join(baseDir, "userdata", "server-runtime.json"), "utf8");
  } catch {
    return null;
  }
  const state = raw.length > DESCRIPTOR_MAX_CHARS ? undefined : parseJson(raw);
  if (!isRecord(state) || state.version !== 1 || state.pid !== process.pid) return null;
  const port = state.port;
  const origin = state.origin;
  if (typeof port !== "number" || !Number.isInteger(port) || port < 1 || port > 65535) return null;
  return origin === `http://127.0.0.1:${port}` ? port : null;
}

// Checks the journal before any session exists: the exact change run, and for each requested stage exactly one
// completed agent step with its own thread. Step results are kept for agent steps only when requested, since
// resolveJobOrigin digests the requested result as it was journaled.
export function planReviewReads(raw: string | null, workflowId: string, stages: string[]): PlanOk | Refusal {
  const parsed = raw === null ? undefined : parseJson(raw);
  const run = isRecord(parsed) ? parsed.run : undefined;
  const rawSteps = isRecord(parsed) ? parsed.steps : undefined;
  if (!isRecord(run) || !Array.isArray(rawSteps)) return readFailure("workflow journal is unreadable");
  if (run.runId !== workflowId || run.workflow !== "change") return refuse("workflow is not the exact change run");
  if (typeof run.status !== "string" || (run.result != null && !isRecord(run.result))) return refuse("workflow result is malformed");

  const wanted = new Set(stages);
  const steps: Array<Record<string, unknown>> = [];
  for (const step of rawSteps) {
    if (!isRecord(step)) return refuse("workflow journal has a malformed step");
    const requested = typeof step.name === "string" && wanted.has(step.name);
    if (requested && step.environmentId != null) return refuse("review step ran in another environment");
    const pinned = typeof step.name === "string" && /^(?:check-(?:worktree|adopt)-preconditions|commit-work(?:-f[1-9][0-9]*)?)$/.test(step.name);
    const packet = step.name === "write-change-record" || typeof step.name === "string"
      && /^(?:pin-triage-r[1-9][0-9]*|spotter(?:-f[1-9][0-9]*)?|check-review-deferrals(?:-f[1-9][0-9]*)?|freeze-standing-snapshot-(?:plan(?:-r[1-9][0-9]*)?|(?:adopt|merge)(?:-f[1-9][0-9]*)?))$/.test(step.name);
    if ((pinned || packet) && (step.environmentId != null || step.kind !== "step")) return refuse("review evidence is not a local workflow step");
    const pin = pinned && isRecord(step.result) ? step.result : null;
    steps.push({
      name: step.name,
      kind: step.kind,
      status: step.status,
      attempts: step.attempts,
      threadId: step.threadId,
      startedAt: step.startedAt,
      endedAt: step.endedAt,
      ...(requested || packet ? { result: step.result } : pin ? {
        result: { ok: pin.ok, baseSha: pin.baseSha, pinnedHead: pin.pinnedHead, head: pin.head },
      } : {}),
    });
  }

  const threads: PlannedThread[] = [];
  for (const stage of stages) {
    const matches = steps.filter((s) => s.name === stage);
    const step = matches[0];
    const threadId = step?.threadId;
    if (matches.length !== 1 || step.kind !== "agent" || step.status !== "completed" || !exactText(threadId)) {
      return refuse(`stage ${stage} is not one completed agent step with a thread`);
    }
    threads.push({ stage, threadId });
  }
  if (new Set(threads.map((t) => t.threadId)).size !== threads.length) return refuse("two requested stages share a thread");

  // Review stages are judged only by the reviewer roster of the run's one successful load-seat-models step. Other stages are not judges.
  const STANDING_PREFIXES = [
    REVIEW_PREFIX,
    "plan-check-",
    "scope-fit-plan-",
    "scope-excl-plan-",
    "scope-fit-adopt-",
    "scope-excl-adopt-",
    "scope-fit-merge-",
    "scope-excl-merge-",
  ];
  const reviewStages = stages.filter((stage) => STANDING_PREFIXES.some((p) => stage.startsWith(p)));
  let reviewers: Roster | undefined;
  if (reviewStages.length > 0) {
    const roster = rosterOf(rawSteps);
    if (!roster) return refuse("reviewer roster is not one successful load-seat-models result");
    reviewers = roster;
    for (const prefix of STANDING_PREFIXES) {
      const group = reviewStages.filter((s) => s.startsWith(prefix));
      if (group.length === 0) continue;
      // Exclude matches belonging to a longer prefix (no overlap here, all prefixes distinct).
      const suffix = reviewSuffixForPrefix(prefix, group, roster);
      if (suffix === null) return refuse("review stages are not one per reviewer under one suffix");
      for (const reviewer of roster) {
        const stage = prefix + reviewer.name + suffix;
        const thread = threads.find((t) => t.stage === stage);
        if (!thread) return refuse("reviewer has no assigned thread");
        thread.instanceId = reviewer.instanceId;
      }
    }
  }

  if (stages.some((s) => s.startsWith("confirm-r"))) {
    const roster = rosterOf(rawSteps);
    if (!roster) return refuse("missing confirmation roster");
    reviewers = roster;
  }

  const runResult = isRecord(run.result) ? run.result : null;
  return {
    ok: true,
    journal: { run: { runId: workflowId, workflow: "change", status: run.status,
      result: runResult && { name: runResult.name, outcome: runResult.outcome } }, steps, ...(reviewers ? { reviewers } : {}) },
    threads,
  };
}

// Keep only names and their assigned providers from the original seat snapshot.
function rosterOf(rawSteps: unknown[]): Roster | null {
  const loads = rawSteps.filter((s) => isRecord(s) && s.name === "load-seat-models");
  const load = loads.length === 1 ? loads[0] : undefined;
  if (!isRecord(load) || load.kind !== "step" || load.status !== "completed" || load.environmentId != null
      || !isRecord(load.result) || load.result.ok !== true) return null;
  const json = load.result.json;
  const seats = typeof json === "string" ? parseJson(json) : undefined;
  if (!isRecord(seats)) return null;
  const list = seats.reviewers;
  if (!Array.isArray(list) || list.length === 0) return null;
  const roster: Roster = [];
  for (const r of list) {
    if (!isRecord(r)) return null;
    const { name, instanceId } = r;
    if (typeof name !== "string" || !REVIEWER_NAME.test(name) || !exactText(instanceId)) return null;
    roster.push({ name, instanceId });
  }
  return new Set(roster.map((r) => r.name)).size === roster.length ? roster : null;
}

// A reviewer name may itself end in -fN or -rN. Try the suffixes after the first full
// name, and accept only one that gives the complete set of requested stages for that prefix.
function reviewSuffixForPrefix(prefix: string, stages: string[], roster: Roster): string | null {
  const wanted = new Set(stages);
  if (!roster.length || wanted.size !== roster.length) return null;
  const first = prefix + roster[0].name;
  const suffixPat = prefix.includes("-plan-") || prefix === "plan-check-"
    ? /^(?:-r[1-9][0-9]*)?$/
    : /^(?:-f[1-9][0-9]*)?$/;
  const fits = stages.filter((stage) => stage.startsWith(first))
    .map((stage) => stage.slice(first.length))
    .filter((suffix) => suffixPat.test(suffix)
      && roster.every((r) => wanted.has(prefix + r.name + suffix)));
  return fits.length === 1 ? fits[0] : null;
}

function parseIssued(raw: string | null): Issued | null {
  const value = raw === null ? undefined : parseJson(raw);
  if (!isRecord(value)) return null;
  const sessionId = value.sessionId;
  if (!exactText(sessionId) || sessionId.startsWith("-")) return null;
  return { sessionId, token: value.token, subject: value.subject, scopes: value.scopes };
}

// Runs the host t3 CLI against this base dir. Resolves stdout, or null on any failure; the error text is dropped.
function runT3(args: string[], baseDir: string, maxBuffer: number): Promise<string | null> {
  return new Promise((done) => {
    // Only local runtime discovery. Do not inherit a remote endpoint or authentication override.
    const env = { HOME: homedir(), PATH: process.env.PATH, T3CODE_HOME: baseDir };
    execFile("t3", [...args, "--base-dir", baseDir], { env, timeout: CLI_TIMEOUT_MS, maxBuffer, windowsHide: true }, (error, stdout) => {
      done(error ? null : stdout);
    });
  });
}

async function revokeSession(baseDir: string, sessionId: string): Promise<boolean> {
  const out = await runT3(["auth", "session", "revoke", sessionId], baseDir, CLI_SMALL_OUTPUT_BYTES);
  return out !== null && out.includes("Revoked session");
}

// The documented sequence on one session: initialize, initialized, then one t3_thread_read per stage thread.
async function readThreads(port: number, token: unknown, plan: PlanOk): Promise<ReviewJobsResult> {
  if (!exactText(token)) return readFailure("issued session has no token");
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  const init = await postMcp(port, headers, {
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: MCP_PROTOCOL_VERSION, capabilities: {}, clientInfo: { name: "review-jobs", version: "1" } },
  });
  const protocolVersion = init?.result?.protocolVersion;
  if (!init || typeof protocolVersion !== "string") return readFailure("T3 read session did not start");
  if (init.session !== undefined) headers["Mcp-Session-Id"] = init.session;
  headers["MCP-Protocol-Version"] = protocolVersion;
  if (!(await postMcp(port, headers, { jsonrpc: "2.0", method: "notifications/initialized", params: {} }))) {
    return readFailure("T3 read session did not initialize");
  }

  const reads: Array<{ stage: string; threadRead: ThreadRead }> = [];
  let id = 1;
  for (const { stage, threadId, instanceId } of plan.threads) {
    id += 1;
    const reply = await postMcp(port, headers, {
      jsonrpc: "2.0",
      id,
      method: "tools/call",
      params: { name: "t3_thread_read", arguments: { threadId, limit: 1, maxCharsPerItem: 1, runLimit: RUN_LIMIT } },
    });
    if (!reply?.result || reply.result.isError === true) return readFailure("review thread read failed");
    const threadRead = threadReadFrom(reply.result, threadId);
    if (!threadRead) return refuse("incomplete or malformed review thread history");
    if (instanceId !== undefined && threadRead.thread.providerInstanceId !== instanceId) {
      return refuse("review thread is not on its assigned instance");
    }
    reads.push({ stage, threadRead });
  }
  return { ok: true, familyByModel: executedFamilies(), journal: plan.journal, reads };
}

// Keeps only the fields resolveJobOrigin reads. A history shorter than runCount is refused: it cannot prove a unique match.
function threadReadFrom(result: Record<string, unknown> | null, threadId: string): ThreadRead | null {
  const content = result?.structuredContent;
  if (!result || result.isError === true || !isRecord(content)) return null;
  const thread = content.thread;
  const recentRuns = content.recentRuns;
  if (!isRecord(thread)) return null;
  const runCount = thread.runCount;
  const providerInstanceId = thread.providerInstanceId;
  if (thread.threadId !== threadId || !Number.isSafeInteger(runCount) || typeof providerInstanceId !== "string") return null;
  if (!Array.isArray(recentRuns) || recentRuns.length !== runCount) return null;
  const runs: Array<Record<string, unknown>> = [];
  for (const run of recentRuns) {
    if (!isRecord(run)) return null;
    runs.push({
      runId: run.runId,
      providerInstanceId: run.providerInstanceId,
      executedModel: run.executedModel,
      status: run.status,
      startedAt: run.startedAt,
      completedAt: run.completedAt,
    });
  }
  return { thread: { threadId, runCount: runCount as number, providerInstanceId }, recentRuns: runs };
}

// One JSON-RPC POST to the loopback /mcp endpoint. A request resolves with its own result; a notification with any 2xx.
// Any other status (redirects included), an unexpected content type, an ambiguous or oversized reply, or a timeout resolves null.
function postMcp(port: number, headers: Record<string, string>, message: Record<string, unknown>): Promise<McpReply | null> {
  const body = JSON.stringify(message);
  const id = message.id;
  return new Promise<McpReply | null>((done) => {
    let text = "";
    let settled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (value: McpReply | null) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      req.destroy();
      done(value);
    };
    const req = request(
      {
        host: "127.0.0.1",
        port,
        path: "/mcp",
        method: "POST",
        agent: false,
        headers: {
          ...headers,
          Accept: "application/json, text/event-stream",
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(body),
        },
      },
      (res) => {
        const status = res.statusCode ?? 0;
        const sessionHeader = res.headers["mcp-session-id"];
        const session = typeof sessionHeader === "string" ? sessionHeader : undefined;
        const type = String(res.headers["content-type"] ?? "").split(";")[0].trim();
        const streamable = type === "application/json" || type === "text/event-stream";
        if (status < 200 || status > 299 || (id !== undefined && !streamable)) {
          res.resume();
          finish(null);
          return;
        }
        if (id === undefined) {
          res.resume();
          finish({ session, result: null });
          return;
        }
        const settle = (complete: boolean) => {
          const messages = parseMessages(text, type, complete);
          if (messages === null) return finish(null);
          const hits = messages.filter((m) => isRecord(m) && m.id === id);
          if (hits.length > 1 || (complete && hits.length === 0)) return finish(null);
          const hit = hits[0];
          if (!isRecord(hit)) return;
          const result = hit.result;
          if (isRecord(result) && hit.error === undefined) finish({ session, result });
          else finish(null);
        };
        res.setEncoding("utf8");
        res.on("data", (chunk: string) => {
          text += chunk;
          if (text.length > MCP_REPLY_MAX_CHARS) finish(null);
          else if (type === "text/event-stream") settle(false);
        });
        res.on("end", () => res.complete ? settle(true) : finish(null));
        res.on("close", () => { if (!res.complete) finish(null); });
        res.on("error", () => finish(null));
      },
    );
    req.on("error", () => finish(null));
    timer = setTimeout(() => finish(null), MCP_REQUEST_TIMEOUT_MS);
    req.end(body);
  });
}

// The JSON-RPC messages in a reply so far. A JSON reply counts only when complete; an event stream yields its complete data lines.
function parseMessages(text: string, type: string, complete: boolean): unknown[] | null {
  if (type === "application/json") {
    if (!complete) return [];
    const value = parseJson(text);
    return value === undefined ? null : [value];
  }
  const lines = text.split("\n");
  const out: unknown[] = [];
  for (const line of complete ? lines : lines.slice(0, -1)) {
    if (!line.startsWith("data:")) continue;
    const value = parseJson(line.slice(5).trim());
    if (value === undefined) return null;
    out.push(value);
  }
  return out;
}

function parseJson(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    return undefined;
  }
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function exactText(v: unknown): v is string {
  return typeof v === "string" && v.trim() !== "" && v === v.trim();
}

function readFailure(reason: string): Refusal {
  return refuse("execution-failure: " + reason);
}

function refuse(reason: string): Refusal {
  return { ok: false, reason };
}
