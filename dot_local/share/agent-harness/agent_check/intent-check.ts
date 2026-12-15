// The T3 workflows' client for `agent-check intent` (CONTRACT.md, "Workflow client"). Personal profile only, like the workflows that import it.
//
// T3 runs a workflow in-process on the server's single Node event loop, so nothing here blocks it: the command runs through async `execFile`
// (the caller wraps the promise in Effect.promise), never the synchronous variant. It never rejects and never throws: a missing binary, a timeout or a bad
// answer is the outcome "error", so a broken check cannot stop a workflow by itself. Only "blocked" is a refusal.
//
// Outcomes: passed (the check ran and nothing was dropped, or its kill switch is off), warn (it flagged something but did not refuse: shadow `count`
// mode, or a refusal already given once), blocked (it refused, exit 2), error (it could not run or its answer was not understood).
import { execFile } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

export type IntentOutcome = "passed" | "warn" | "blocked" | "error";

/** The HTTP 429 diagnostic `agent-check intent` prints on stderr as `rate-limit: {...}`. Python decides which names and codes may appear (adapters/openrouter.py);
 * this client checks only the shape, so nothing here can drift from that list. Every key is optional except `status`. */
export interface RateLimitDiagnostic {
  status: 429;
  provider_name?: string;
  provider_code?: number;
  error_type?: string;
  limit_source?: string;
  ratelimit_limit?: number;
  ratelimit_remaining?: number;
  ratelimit_reset?: number;
  retry_after_s?: number;
  /** Retry-After as an HTTP date, re-formatted by agent-check as ISO-8601 UTC. */
  retry_after_utc?: string;
  /** The names of the fields that were present but left out (field names only, never their values). */
  omitted?: string[];
}

export interface IntentResult {
  outcome: IntentOutcome;
  /** One short machine-readable reason: the check's own outcome word, or why it could not run. Never the owner's text. A plan refusal that named a requirement reads `requirement 7 of 18 (0.97)`. */
  detail: string;
  /** The first 120 characters of the requirement a plan refusal named (owner text). Only a plan check that named one has it; the caller puts it in the owner-facing ask and nowhere else. */
  quote?: string;
  /** Only with outcome `error`: the cause, cut to 300 characters (the CLI's `error:` line on stderr, else its stderr, else the exit reason). Never the owner's text. Absent on every other outcome. */
  error?: string;
  /** Only with outcome `error` from an HTTP 429: the checked diagnostic. Logged by the caller, never put in a message. Absent otherwise. */
  rateLimit?: RateLimitDiagnostic;
}

const ERROR_TEXT_LIMIT = 300;

/** The only model a merge-gate call names: the size-only fallback after a whole-patch input-limit refusal (`wholePatchOverLimit`). Nothing else selects it. */
const WHOLE_PATCH_FALLBACK_MODEL = "nace-ai/drex-max-v2";
export { WHOLE_PATCH_FALLBACK_MODEL };

/** The cause of an `error` outcome, for the journal and the stage log: the CLI's `error:` line, else its trimmed stderr, else why it did not answer. */
function errorTextOf(res: CommandResult, why: string): string {
  const cause = /^error:\s*(.+)$/m.exec(res.stderr)?.[1]?.trim() || res.stderr.trim() || why;
  return cause.slice(0, ERROR_TEXT_LIMIT);
}

export interface CommandResult {
  /** The exit code, or null when the command could not start or was killed (timeout). */
  code: number | null;
  stdout: string;
  stderr: string;
  /** True when the command was killed for running past its timeout (even if it trapped the signal and exited with a number). Absent on a result a test builds by hand. */
  timedOut?: boolean;
}

const RATE_LIMIT_LINE = /^rate-limit: (\{.*\})$/m;
// The field names that `omitted` may list: the diagnostic's own keys for present values that did not pass (names only, never values).
const OMITTABLE_FIELDS: readonly string[] = ["provider_name", "provider_code", "error_type", "limit_source"];
const isSafeInt = (v: unknown, lo: number, hi: number): v is number => typeof v === "number" && Number.isSafeInteger(v) && v >= lo && v <= hi;
const isShortText = (v: unknown): v is string => typeof v === "string" && v.length > 0 && v.length <= 64;

/** The 429 diagnostic from the CLI's `rate-limit:` stderr line, or undefined. Only shape is checked: a value of the wrong type or range is dropped,
 * unknown keys are dropped, and a line that is not a 429 diagnostic gives nothing. */
export function rateLimitOf(res: CommandResult): RateLimitDiagnostic | undefined {
  const line = RATE_LIMIT_LINE.exec(res.stderr)?.[1];
  if (!line) return undefined;
  let raw: unknown;
  try {
    raw = JSON.parse(line);
  } catch {
    return undefined;
  }
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return undefined;
  const d = raw as Record<string, unknown>;
  if (d.status !== 429) return undefined;
  const out: RateLimitDiagnostic = { status: 429 };
  if (isShortText(d.provider_name)) out.provider_name = d.provider_name;
  if (isSafeInt(d.provider_code, 100, 599)) out.provider_code = d.provider_code;
  if (isShortText(d.error_type)) out.error_type = d.error_type;
  if (isShortText(d.limit_source)) out.limit_source = d.limit_source;
  if (isSafeInt(d.ratelimit_limit, 0, Number.MAX_SAFE_INTEGER)) out.ratelimit_limit = d.ratelimit_limit;
  if (isSafeInt(d.ratelimit_remaining, 0, Number.MAX_SAFE_INTEGER)) out.ratelimit_remaining = d.ratelimit_remaining;
  if (isSafeInt(d.ratelimit_reset, 0, Number.MAX_SAFE_INTEGER)) out.ratelimit_reset = d.ratelimit_reset;
  if (isSafeInt(d.retry_after_s, 0, 86400)) out.retry_after_s = d.retry_after_s;
  if (typeof d.retry_after_utc === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(d.retry_after_utc)) out.retry_after_utc = d.retry_after_utc;
  if (Array.isArray(d.omitted) && d.omitted.every((k) => typeof k === "string" && OMITTABLE_FIELDS.includes(k))) out.omitted = d.omitted as string[];
  return out;
}

/** Runs a command without blocking the event loop. Never rejects: a failure to start, a timeout and a non-zero exit all come back as a result. `cwd` runs it in that folder; `input` is written to its stdin (none by default). */
export function runCommand(bin: string, args: string[], opts: { timeout: number; cwd?: string; input?: string }): Promise<CommandResult> {
  return new Promise((resolve) => {
    const child = execFile(bin, args, { timeout: opts.timeout, encoding: "utf8", maxBuffer: 4 * 1024 * 1024, ...(opts.cwd ? { cwd: opts.cwd } : {}) }, (err, stdout, stderr) => {
      const code = err ? (typeof (err as { code?: unknown }).code === "number" ? ((err as { code: number }).code) : null) : 0;
      // Node sets `killed` only when it sent the timeout kill; a failed start or a buffer overrun carries a string `code`, so neither reads as a timeout.
      const timedOut = !!err && (err as { killed?: boolean }).killed === true && typeof (err as { code?: unknown }).code !== "string";
      resolve({ code, stdout: String(stdout ?? ""), stderr: String(stderr ?? ""), timedOut });
    });
    child.stdin?.on("error", () => {});
    child.stdin?.end(opts.input ?? "");
  });
}

/** The agent-check binary: `override` (a test's stand-in) when set, else the personal install. */
export function agentCheckBin(override: string | undefined): string {
  return override || path.join(os.homedir(), ".local/bin/agent-check");
}

/** Maps what `agent-check intent` printed and exited with to an outcome. Exit 0 prints `intent-preservation: <outcome>`; exit 2 is a refusal or a bad argument. */
export function classifyIntentResult(res: CommandResult): IntentResult {
  if (res.code === null) return { outcome: "error", detail: "could not run (missing binary or timeout)", error: errorTextOf(res, res.timedOut ? "timed out" : "could not start") };
  if (res.code === 2) {
    // A refusal names its rule and playbook on stderr; any other exit-2 message is an invalid argument.
    if (!/intent-preservation \/ playbook:/.test(res.stderr)) return { outcome: "error", detail: "invalid-arg", error: errorTextOf(res, "exit 2") };
    // A plan refusal that could name a requirement has a second line: `refused requirement 7/18 (0.97) "<first 120 characters>"`. Without it (delivered checks, or naming failed) the detail is `refused`.
    const named = /^refused requirement (\d+)\/(\d+) \(([0-9.]+)\) "(.*)"\s*$/m.exec(res.stderr);
    return named
      ? { outcome: "blocked", detail: `requirement ${named[1]} of ${named[2]} (${named[3]})`, quote: named[4] }
      : { outcome: "blocked", detail: "refused" };
  }
  if (res.code !== 0) return { outcome: "error", detail: `exit ${res.code}`, error: errorTextOf(res, `exit ${res.code}`) };
  const word = /^intent-preservation:\s*(\S+)/m.exec(res.stdout)?.[1];
  switch (word) {
    case "pass":
    case "skipped-off":
      return { outcome: "passed", detail: word };
    case "counted":
    case "let-through":
      return { outcome: "warn", detail: word };
    case "error-let-through": {
      const rateLimit = rateLimitOf(res);
      return { outcome: "error", detail: word, error: errorTextOf(res, "no reason printed"), ...(rateLimit ? { rateLimit } : {}) };
    }
    default:
      return { outcome: "error", detail: "unreadable answer", error: errorTextOf(res, "no reason printed") };
  }
}

/**
 * Asks `agent-check intent` whether any owner intent was dropped between `ownerIntent` and what was `delivered` (a plan, or a diff stat).
 * `turnKey` scopes refuse-once: pass something unique to the run (its name or the PR URL), or one refusal would silence every later run.
 * The model and timeout are the CLI's own, except that `wholePatchOverLimit` names WHOLE_PATCH_FALLBACK_MODEL. A plan check makes up to four calls (the gate, then up to three naming batches); the CLI's per-call timeout bounds the worst case at 22 s, inside this 30 s.
 */
export function runAgentCheckIntent(opts: {
  bin: string;
  ownerIntent: string;
  asks?: string;
  delivered: string;
  turnKey: string;
  timeoutMs?: number;
  /** "plan" when `delivered` is a plan (the change workflow): the check uses the plan question and names the requirement it refused. Left out (merge-gate), the call is the delivered check, its arguments unchanged. */
  kind?: "plan" | "delivered";
  /** Merge-gate's one size-only fallback: the whole patch was refused as over the default model's input limit, so the call names WHOLE_PATCH_FALLBACK_MODEL. A plan call ignores it. Left out, the arguments are unchanged. */
  wholePatchOverLimit?: boolean;
}): Promise<IntentResult> {
  return (async () => {
    let dir: string | undefined;
    try {
      dir = await fs.promises.mkdtemp(path.join(os.tmpdir(), "agent-check-intent-"));
      const messages = path.join(dir, "messages.txt");
      const delivered = path.join(dir, "delivered.txt");
      await fs.promises.writeFile(messages, opts.ownerIntent, "utf8");
      await fs.promises.writeFile(delivered, opts.delivered, "utf8");
      const args = ["intent", "--messages", messages, "--diff-stat", delivered, "--turn-key", opts.turnKey];
      if (opts.kind === "plan") args.push("--kind", "plan");
      else if (opts.wholePatchOverLimit) args.push("--model", WHOLE_PATCH_FALLBACK_MODEL);
      if (opts.asks?.trim()) {
        const asks = path.join(dir, "asks.txt");
        await fs.promises.writeFile(asks, opts.asks, "utf8");
        args.push("--asks", asks);
      }
      return classifyIntentResult(await runCommand(opts.bin, args, { timeout: opts.timeoutMs ?? 30_000 }));
    } catch (err) {
      const message = String((err as Error)?.message ?? err);
      return { outcome: "error" as const, detail: message.slice(0, 120), error: message.slice(0, ERROR_TEXT_LIMIT) };
    } finally {
      if (dir) await fs.promises.rm(dir, { recursive: true, force: true }).catch(() => {});
    }
  })();
}

/** True when `agent-check intent` refused the plan or diff, including `once`-mode `let-through` on a repeat call. */
export function isIntentRefusal(res: { outcome: string; detail?: string }): boolean {
  return res.outcome === "blocked" || (res.outcome === "warn" && res.detail === "let-through");
}

export interface ChurnRoundInput {
  round: number;
  findings: string[];
  /** The change since the previous round of the same kind (empty on the first round). */
  diff: string;
  diffStat: string;
}

export interface ChurnVerdict {
  /** progress: keep repairing. churn: stop. uncertain: stop too (a judge that cannot tell never lets a loop run on). */
  verdict: "progress" | "churn" | "uncertain";
  summary: string;
  /** hash, no-op, model, off, or error (the judge could not run). */
  source: string;
  /** Only with source `error`: the cause, cut to 300 characters (the CLI's `error:` line, else its stderr, else why it did not answer, else its soft-failure summary). Never the owner's text. Absent on every other source. */
  error?: string;
}

/**
 * Asks `agent-check churn` whether the rounds of one repair loop (`kind`: plan, gaps or review; every round of that kind, oldest first, the last is the current one) are making progress.
 * The rounds go on stdin as JSON. It never rejects and never throws: a missing binary, a timeout, a non-zero exit or an unreadable answer is the verdict "uncertain" with source "error".
 * The CLI's own soft failure (exit 0 with source "error", how a model 429 usually arrives) comes back the same way: source "error", with its summary as the cause.
 * Every source-"error" verdict carries `error`, the cause for the owner's question and the stage log. `summary` is the same text as before.
 * The model and timeout are the CLI's own; no model is named here.
 */
export function runAgentCheckChurn(opts: { bin: string; kind: "plan" | "gaps" | "review"; rounds: ChurnRoundInput[]; timeoutMs?: number }): Promise<ChurnVerdict> {
  return (async () => {
    const error = (why: string, cause: string = why): ChurnVerdict => ({ verdict: "uncertain", summary: `churn judge unavailable: ${why}`, source: "error", error: cause.slice(0, ERROR_TEXT_LIMIT) });
    try {
      const res = await runCommand(opts.bin, ["churn"], { timeout: opts.timeoutMs ?? 60_000, input: JSON.stringify({ kind: opts.kind, rounds: opts.rounds }) });
      if (res.code === null) return error("could not run (missing binary or timeout)", errorTextOf(res, "could not run (missing binary or timeout)"));
      if (res.code !== 0) return error(`exit ${res.code}`, errorTextOf(res, `exit ${res.code}`));
      const parsed = JSON.parse(res.stdout.trim().split("\n").pop() ?? "");
      if (!["progress", "churn", "uncertain"].includes(parsed?.verdict)) return error("unreadable answer");
      const summary = String(parsed.summary ?? "").slice(0, 300);
      const source = String(parsed.source ?? "model");
      if (source === "error") return { verdict: parsed.verdict, summary, source, error: summary };
      return { verdict: parsed.verdict, summary, source };
    } catch (err) {
      const message = String((err as Error)?.message ?? err);
      return error(message.slice(0, 120), message.slice(0, ERROR_TEXT_LIMIT));
    }
  })();
}
