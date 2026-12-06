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

export interface IntentResult {
  outcome: IntentOutcome;
  /** One short machine-readable reason: the check's own outcome word, or why it could not run. Never the owner's text. */
  detail: string;
}

export interface CommandResult {
  /** The exit code, or null when the command could not start or was killed (timeout). */
  code: number | null;
  stdout: string;
  stderr: string;
}

/** Runs a command without blocking the event loop. Never rejects: a failure to start, a timeout and a non-zero exit all come back as a result. `cwd` runs it in that folder; `input` is written to its stdin (none by default). */
export function runCommand(bin: string, args: string[], opts: { timeout: number; cwd?: string; input?: string }): Promise<CommandResult> {
  return new Promise((resolve) => {
    const child = execFile(bin, args, { timeout: opts.timeout, encoding: "utf8", maxBuffer: 4 * 1024 * 1024, ...(opts.cwd ? { cwd: opts.cwd } : {}) }, (err, stdout, stderr) => {
      const code = err ? (typeof (err as { code?: unknown }).code === "number" ? ((err as { code: number }).code) : null) : 0;
      resolve({ code, stdout: String(stdout ?? ""), stderr: String(stderr ?? "") });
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
  if (res.code === null) return { outcome: "error", detail: "could not run (missing binary or timeout)" };
  if (res.code === 2) {
    // A refusal names its rule and playbook on stderr; any other exit-2 message is an invalid argument.
    return /intent-preservation \/ playbook:/.test(res.stderr)
      ? { outcome: "blocked", detail: "refused" }
      : { outcome: "error", detail: "invalid-arg" };
  }
  if (res.code !== 0) return { outcome: "error", detail: `exit ${res.code}` };
  const word = /^intent-preservation:\s*(\S+)/m.exec(res.stdout)?.[1];
  switch (word) {
    case "pass":
    case "skipped-off":
      return { outcome: "passed", detail: word };
    case "counted":
    case "let-through":
      return { outcome: "warn", detail: word };
    case "error-let-through":
      return { outcome: "error", detail: word };
    default:
      return { outcome: "error", detail: "unreadable answer" };
  }
}

/**
 * Asks `agent-check intent` whether any owner intent was dropped between `ownerIntent` and what was `delivered` (a plan, or a diff stat).
 * `turnKey` scopes refuse-once: pass something unique to the run (its name or the PR URL), or one refusal would silence every later run.
 * The default model and timeout are the CLI's own; no model is named here.
 */
export function runAgentCheckIntent(opts: {
  bin: string;
  ownerIntent: string;
  asks?: string;
  delivered: string;
  turnKey: string;
  timeoutMs?: number;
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
      if (opts.asks?.trim()) {
        const asks = path.join(dir, "asks.txt");
        await fs.promises.writeFile(asks, opts.asks, "utf8");
        args.push("--asks", asks);
      }
      return classifyIntentResult(await runCommand(opts.bin, args, { timeout: opts.timeoutMs ?? 30_000 }));
    } catch (err) {
      return { outcome: "error" as const, detail: String((err as Error)?.message ?? err).slice(0, 120) };
    } finally {
      if (dir) await fs.promises.rm(dir, { recursive: true, force: true }).catch(() => {});
    }
  })();
}

export type Verdict = "pass" | "fail" | "unknown";

/** True when `agent-check intent` refused the plan or diff, including `once`-mode `let-through` on a repeat call. */
export function isIntentRefusal(res: { outcome: string; detail?: string }): boolean {
  return res.outcome === "blocked" || (res.outcome === "warn" && res.detail === "let-through");
}

/**
 * What a reviewer's reply decided. Only a word that follows the label `verdict` counts (markdown, `*`, `_`, `#`, `>` and a colon or dash are ignored),
 * so "tests pass ... VERDICT: NEEDS REVISION" is a fail, not a pass. Fenced code blocks and mid-sentence inline code spans are ignored so quoting
 * `` `VERDICT: FAIL` `` in a passing review does not flip it, while a standalone backtick-wrapped verdict line (`` `VERDICT: PASS` ``) still counts.
 * PASS is "pass"; FAIL, NEEDS REVISION and GAPS are "fail". A reply with two different labelled verdicts is a "fail", and one with none is "unknown":
 * every caller treats anything but "pass" as a failure. It reads the whole reply: slice after parsing, never before.
 */
export function parseVerdict(text: string): Verdict {
  const withoutFences = String(text ?? "").replace(/```[\s\S]*?```/g, " ");
  const cleanedLines = withoutFences.split("\n").map((line) => {
    const trimmed = line.trim();
    const standalone = /^`([^`]+)`$/.exec(trimmed);
    if (standalone) return standalone[1];
    return line.replace(/`[^`]*`/g, " ");
  });
  const flat = cleanedLines.join("\n").replace(/[*_#>]/g, " ");
  const found = [...flat.matchAll(/\bverdict\b\s*[:\-\u2013\u2014]?\s*(pass|needs\s+revision|fail|gaps)\b/gi)].map((m) => m[1].toLowerCase().replace(/\s+/g, " "));
  if (found.length === 0) return "unknown";
  return found.every((v) => v === "pass") ? "pass" : "fail";
}

export interface CheckinVerdict {
  /** True only for a labelled PASS, with at least one ask row and no row that is dropped, half-wired or deviated. */
  pass: boolean;
  /** How many `ASK | explicit/implicit | status | file:line` rows the reply held. */
  rows: number;
  /** How many of those rows were dropped, half-wired or deviated. */
  gaps: number;
}

/** Reads a dropped-asks check-in: `VERDICT: PASS|GAPS`, then one row per ask (`ASK | explicit/implicit | status | file:line`). A PASS with a gap row, or with no data rows at all, is not a pass. */
export function parseCheckin(text: string): CheckinVerdict {
  const withoutFences = String(text ?? "").replace(/```[\s\S]*?```/g, " ");
  let rows = 0;
  let gaps = 0;
  for (const rawLine of withoutFences.split("\n")) {
    if ((rawLine.match(/\|/g) ?? []).length < 2) continue;
    const parts = rawLine.split("|").map((c) => c.trim());
    if (parts.length > 0 && parts[0] === "") parts.shift();
    if (parts.length > 0 && parts[parts.length - 1] === "") parts.pop();
    if (parts.length < 3) continue;
    if (parts.every((c) => /^:?-{2,}:?$/.test(c))) continue;
    const statusCell = parts[2].replace(/[*_`]/g, "").trim().toLowerCase().replace(/\s+/g, " ");
    const match = /^(done|dropped|half[- ]wired|deviated)$/.exec(statusCell);
    if (!match) continue;
    rows += 1;
    if (match[1] !== "done") gaps += 1;
  }
  return { pass: parseVerdict(text) === "pass" && rows > 0 && gaps === 0, rows, gaps };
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
}

/**
 * Asks `agent-check churn` whether the rounds of one repair loop (`kind`: plan, gaps or review; every round of that kind, oldest first, the last is the current one) are making progress.
 * The rounds go on stdin as JSON. It never rejects and never throws: a missing binary, a timeout, a non-zero exit or an unreadable answer is the verdict "uncertain" with source "error".
 * The model and timeout are the CLI's own; no model is named here.
 */
export function runAgentCheckChurn(opts: { bin: string; kind: "plan" | "gaps" | "review"; rounds: ChurnRoundInput[]; timeoutMs?: number }): Promise<ChurnVerdict> {
  return (async () => {
    const error = (why: string): ChurnVerdict => ({ verdict: "uncertain", summary: `churn judge unavailable: ${why}`, source: "error" });
    try {
      const res = await runCommand(opts.bin, ["churn"], { timeout: opts.timeoutMs ?? 60_000, input: JSON.stringify({ kind: opts.kind, rounds: opts.rounds }) });
      if (res.code === null) return error("could not run (missing binary or timeout)");
      if (res.code !== 0) return error(`exit ${res.code}`);
      const parsed = JSON.parse(res.stdout.trim().split("\n").pop() ?? "");
      if (!["progress", "churn", "uncertain"].includes(parsed?.verdict)) return error("unreadable answer");
      return { verdict: parsed.verdict, summary: String(parsed.summary ?? "").slice(0, 300), source: String(parsed.source ?? "model") };
    } catch (err) {
      return error(String((err as Error)?.message ?? err).slice(0, 120));
    }
  })();
}
