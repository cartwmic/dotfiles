import { spawnSync } from "node:child_process";
import { appendFileSync, closeSync, constants, existsSync, fstatSync, fsyncSync, mkdirSync, openSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { amend, contractDigest, evaluate, freeze, ownerNone, render, verifyAmendChain } from "./kernel.ts";
import type { Contract, Delta, Evidence, Target } from "./kernel.ts";
import { foldItems, parseStore, validateAmendRecord, validateContract, validateDeltas, validateEvidence, validateTarget } from "./validate.ts";
import type { Check } from "./validate.ts";

// Command-line entry for the obligation kernel. Exit 0: holds or accepted. Exit 1: evidence refused.
// Exit 2: bad input (bad JSON or shape, missing file, unknown command, bad args); nothing is changed.
// Exit 3: execution failure (the log cannot be written).

class BadInput extends Error {}

type Flags = Record<string, string>;
type Outcome = {
  code: number;
  lines: string[];
  verdict: string;
  contractSha: string;
  unmet: string[];
  meta?: Record<string, unknown>;
};

function flags(rest: string[]): Flags {
  const out: Flags = {};
  for (let i = 0; i < rest.length; i = i + 2) {
    const key = rest[i] as string;
    const value = rest[i + 1];
    if (key.slice(0, 2) !== "--" || value === undefined) throw new BadInput("bad-args");
    out[key] = value;
  }
  return out;
}

function need(f: Flags, name: string): string {
  const v = f["--" + name];
  if (v === undefined) throw new BadInput("bad-args");
  return v;
}

function load(path: string): unknown {
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    throw new BadInput("no-file");
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new BadInput("bad-json");
  }
}

// A failed container check stops the command before any evaluation. The message names the field.
function must(c: Check): void {
  if (!c.ok) throw new BadInput("field=" + c.field + " reason=" + c.reason);
}

// The evaluator checks individual evidence fields and reports unmet requirements (exit 1).
function doEvaluate(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const evidence = load(need(f, "evidence"));
  const target = load(need(f, "target"));
  must(validateContract(contract));
  must(validateEvidence(evidence));
  must(validateTarget(target));
  const result = evaluate(contract as Contract, evidence as Evidence[], target as Target, ownerNone());
  const lines = render(result);
  if (result.verdict === "holds") lines.push("VERDICT holds");
  const unmet: string[] = [];
  for (const r of result.rows) {
    if (r.status === "violated") unmet.push(r.row + ":violated");
    else if (r.status === "unproven") unmet.push(r.row + ":" + r.causes.join(";"));
  }
  const code = result.verdict === "holds" ? 0 : 1;
  const refusedRows = result.rows.filter((r) => r.status !== "holds").length;
  const t = target as Target;
  const meta = { head: t.head, tree: t.tree ?? null, base: t.base ?? null, rows_refused: refusedRows };
  return { code, lines, verdict: result.verdict, contractSha: contractDigest(contract as Contract), unmet, meta };
}

function doFreeze(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const sentences = load(need(f, "sentences"));
  must(validateContract(contract));
  if (!Array.isArray(sentences)) throw new BadInput("field=sentences reason=must be an array");
  const result = freeze(contract as Contract, sentences as string[]);
  const sha = contractDigest(contract as Contract);
  if (result.ok) return { code: 0, lines: ["FROZEN " + result.sha256], verdict: "frozen", contractSha: sha, unmet: [] };
  const lines = ["REFUSED freeze uncovered=" + result.uncovered.length];
  return { code: 1, lines, verdict: "refused", contractSha: sha, unmet: [] };
}

function doAmend(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const deltas = load(need(f, "deltas"));
  must(validateContract(contract));
  must(validateDeltas(deltas));
  const list = deltas as unknown[];
  const sha = contractDigest(contract as Contract);
  let current = contract as Contract;
  const lines: string[] = [];
  let refused = 0;
  for (let i = 0; i < list.length; i = i + 1) {
    const delta = list[i] as Delta;
    const author = typeof delta?.author === "string" ? delta.author : "";
    const result = amend(current, delta, author, ownerNone());
    if (result.ok) {
      current = result.contract;
      lines.push("ACCEPTED delta=" + i);
    } else {
      refused = refused + 1;
      lines.push("REFUSED delta=" + i + " reason=" + result.reason);
    }
  }
  const code = refused > 0 ? 1 : 0;
  return { code, lines, verdict: refused > 0 ? "refused" : "accepted", contractSha: sha, unmet: [] };
}

// Replays a typed amendment chain from a frozen contract and the digest freeze printed.
function doChain(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const records = load(need(f, "records"));
  const digest = need(f, "digest");
  must(validateContract(contract));
  if (!Array.isArray(records)) throw new BadInput("field=records reason=must be an array");
  for (const r of records) must(validateAmendRecord(r));
  const sha = contractDigest(contract as Contract);
  const result = verifyAmendChain(contract as Contract, digest, records, ownerNone());
  if (result.ok) {
    return { code: 0, lines: ["ACCEPTED chain records=" + records.length + " digest=" + result.digest], verdict: "accepted", contractSha: sha, unmet: [] };
  }
  const lines = ["REFUSED chain index=" + result.index + " reason=" + result.reason];
  return { code: 1, lines, verdict: "refused", contractSha: sha, unmet: [] };
}

// Open items. The CLI owns this store: $XDG_STATE_HOME/agent-harness/obl-items.jsonl, one JSON record per
// line, append-only. The record rules and the fold live in validate.ts, shared with `store append`.
// `store init` is the only action that creates it, with a marker beside it. Readers never create or repair
// it. A missing, unreadable or corrupt store is an execution failure (exit 3), so it can never look like an
// empty list.

// Named store failures, printed as "EXECUTION-FAILURE <name>" with exit 3.
class StoreFailure extends Error {}

function stateDir(): string {
  const env = process.env;
  if (env.XDG_STATE_HOME) return join(env.XDG_STATE_HOME, "agent-harness");
  return join(homedir(), ".local", "state", "agent-harness");
}

function itemsPath(): string {
  return join(stateDir(), "obl-items.jsonl");
}

function markerPath(): string {
  return join(stateDir(), "obl-items.installed");
}

// Explicit first install. The marker is written before the store, so a store lost later reads as
// store-missing, never as a fresh empty one. Existing files are refused, never overwritten.
function storeInit(): Outcome {
  if (existsSync(markerPath()) || existsSync(itemsPath())) {
    return { code: 1, lines: ["REFUSED store-init reason=already-installed"], verdict: "refused", contractSha: "", unmet: [] };
  }
  try {
    mkdirSync(stateDir(), { recursive: true, mode: 0o700 });
    writeFileSync(markerPath(), "installed " + new Date().toISOString() + "\n", { flag: "wx", mode: 0o600 });
    writeFileSync(itemsPath(), "", { flag: "wx", mode: 0o600 });
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === "EEXIST") {
      return { code: 1, lines: ["REFUSED store-init reason=already-installed"], verdict: "refused", contractSha: "", unmet: [] };
    }
    throw new StoreFailure("store-init-failed");
  }
  return { code: 0, lines: ["STORE initialized"], verdict: "initialized", contractSha: "", unmet: [] };
}

// `store append` sends one transition on stdin. Take the lock on the existing file
// descriptor before reading. The locking command gets that descriptor as fd 3, so the lock
// lasts until this process closes its copy. No lock file, stale lock recovery or create-on-read.
//
// On Linux the lock is util-linux flock at /usr/bin/flock, run by absolute path with no shell
// or PATH: shared (-s) for reads, exclusive (-x) for appends, 5 s wait. Python 3 fcntl is used
// on other platforms, and where that flock is absent before any lock attempt. A failed or
// timed-out lock is store-lock and is never retried.
const FLOCK = "/usr/bin/flock";

function lockCommand(append: boolean): { bin: string; args: string[] } {
  if (process.platform === "linux" && existsSync(FLOCK)) {
    return { bin: FLOCK, args: [append ? "-x" : "-s", "-w", "5", "3"] };
  }
  const mode = append ? "LOCK_EX" : "LOCK_SH";
  return { bin: "python3", args: ["-I", "-c", "import fcntl; fcntl.flock(3, fcntl." + mode + ")"] };
}

function storeAccess(append: boolean): Outcome {
  let next: unknown;
  if (append) {
    try {
      next = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(readFileSync(0)));
    } catch {
      throw new BadInput("bad-json");
    }
  }
  let fd: number;
  try {
    const flags = append ? constants.O_RDWR | constants.O_APPEND : constants.O_RDONLY;
    fd = openSync(itemsPath(), flags | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  } catch (e) {
    throw new StoreFailure((e as NodeJS.ErrnoException).code === "ENOENT" ? "store-missing" : "store-unreadable");
  }
  try {
    if (!fstatSync(fd).isFile()) throw new StoreFailure("store-unreadable");
    const lock = lockCommand(append);
    const locked = spawnSync(lock.bin, lock.args, {
      stdio: ["ignore", "ignore", "ignore", fd], timeout: 5000,
    });
    if (locked.status !== 0) throw new StoreFailure("store-lock");
    let text: string;
    try {
      text = new TextDecoder("utf-8", { fatal: true }).decode(readFileSync(fd));
    } catch {
      throw new StoreFailure("store-unreadable");
    }
    const parsed = parseStore(text);
    if (!parsed.ok) throw new StoreFailure("store-corrupt line=" + parsed.line + " field=" + parsed.field + " reason=" + parsed.reason);
    if (append) parsed.records.push(next);
    const folded = foldItems(parsed.records);
    if (!folded.ok) {
      const detail = "field=" + folded.field + " reason=" + folded.reason;
      if (append && folded.line === parsed.records.length) throw new BadInput(detail);
      throw new StoreFailure("store-corrupt line=" + folded.line + " " + detail);
    }
    if (append) {
      try {
        writeFileSync(fd, JSON.stringify(next) + "\n");
        fsyncSync(fd);
      } catch {
        throw new StoreFailure("store-write");
      }
      return { code: 0, lines: ["STORE appended"], verdict: "appended", contractSha: "", unmet: [] };
    }
    const body = { ok: true, read_at: new Date().toISOString(), items: folded.items };
    return { code: 0, lines: [JSON.stringify(body)], verdict: "listed", contractSha: "", unmet: [] };
  } finally {
    closeSync(fd);
  }
}

// OBLIGATIONS_MODE: unset means enforce. Only enforce and report are known. Any other value, even empty,
// is an execution failure before any input is read. The exit codes do not depend on the mode; the
// workflows decide what a refusal does. The mode is written to the log line.
function resolveMode(): string | undefined {
  const raw = process.env.OBLIGATIONS_MODE;
  if (raw === undefined) return "enforce";
  return raw === "enforce" || raw === "report" ? raw : undefined;
}

function run(cmd: string, rest: string[]): Outcome {
  if (cmd === "open") {
    if (rest.length !== 1 || rest[0] !== "--json") throw new BadInput("bad-args");
    return storeAccess(false);
  }
  if (cmd === "store") {
    if (rest.length === 1 && rest[0] === "append") return storeAccess(true);
    if (rest.length !== 1 || rest[0] !== "init") throw new BadInput("bad-args");
    return storeInit();
  }
  const f = flags(rest);
  if (cmd === "evaluate") return doEvaluate(f);
  if (cmd === "freeze") return doFreeze(f);
  if (cmd === "amend") return doAmend(f);
  if (cmd === "chain") return doChain(f);
  throw new BadInput("unknown-cmd");
}

function logPath(): string {
  const env = process.env;
  if (env.OBL_LOG) return env.OBL_LOG;
  if (env.XDG_STATE_HOME) return join(env.XDG_STATE_HOME, "agent-harness", "obl.jsonl");
  return join(homedir(), ".local", "state", "agent-harness", "obl.jsonl");
}

// Any failure to write the log is a failed write. The caller turns it into an execution failure.
function writeLog(record: Record<string, unknown>): boolean {
  const path = logPath();
  const line = JSON.stringify(record) + "\n";
  try {
    // A log override must never turn a read or refusal into a store append.
    if (process.env.OBL_LOG) {
      for (const protectedPath of [itemsPath(), markerPath()]) {
        if (resolve(path) === resolve(protectedPath)) return false;
        const dest = statSync(path, { throwIfNoEntry: false });
        const store = statSync(protectedPath, { throwIfNoEntry: false });
        if (dest && store && dest.dev === store.dev && dest.ino === store.ino) return false;
      }
    }
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
    const log = openSync(path, constants.O_APPEND | constants.O_CREAT | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
    try {
      appendFileSync(log, line);
    } finally {
      closeSync(log);
    }
    return true;
  } catch {
    return false;
  }
}

// The outcome name in the log follows the exit code: pass, refused, bad-input, execution-failure.
const OUTCOME_BY_CODE = ["pass", "refused", "bad-input", "execution-failure"];

// Any error that is not bad input is an execution failure: exit 3, one named line, no stack trace.
function executionFailure(reason: string): Outcome {
  return { code: 3, lines: ["EXECUTION-FAILURE " + reason], verdict: "execution-failure", contractSha: "", unmet: [] };
}

// Optional identifiers come from the caller's environment. The CLI has no other source for them, so
// a missing one is logged as null, never invented.
function envText(name: string): string | null {
  const v = process.env[name];
  return v === undefined || v === "" ? null : v;
}

function envRound(): number | null {
  const v = process.env.OBL_ROUND;
  return v !== undefined && /^[0-9]+$/.test(v) ? Number(v) : null;
}

function main(): void {
  const started = Date.now();
  const args = process.argv.slice(2);
  const cmd = args[0] ?? "";
  const mode = resolveMode();
  let out: Outcome;
  let crashed = false;
  if (mode === undefined) {
    out = executionFailure("mode-unknown");
  } else {
    try {
      out = run(cmd, args.slice(1));
    } catch (e) {
      crashed = !(e instanceof BadInput) && !(e instanceof StoreFailure);
      if (e instanceof BadInput) out = { code: 2, lines: ["BAD-INPUT " + e.message], verdict: "bad-input", contractSha: "", unmet: [] };
      else if (e instanceof StoreFailure) out = executionFailure(e.message);
      else out = executionFailure("exception");
    }
  }
  const utc = new Date(started).toISOString();
  const duration = Date.now() - started;
  const record = {
    utc,
    run_id: envText("OBL_RUN_ID"),
    action_id: envText("OBL_ACTION_ID"),
    stage: envText("OBL_STAGE"),
    cmd,
    head: null,
    tree: null,
    base: null,
    contract_sha256: out.contractSha === "" ? null : out.contractSha,
    verdict: out.verdict,
    outcome: OUTCOME_BY_CODE[out.code],
    mode: mode ?? "unknown",
    rows_refused: null,
    unmet: out.unmet,
    // The CLI cannot see cache reuse or skipped tests. The suite wrapper that runs them records those.
    reused: null,
    skips: null,
    crashed,
    round: envRound(),
    duration_ms: duration,
    // Time to first useful proof starts at the caller's run, which one CLI call cannot see. The caller sets it.
    first_useful_proof_ms: null,
    ...out.meta,
  };
  if (!writeLog(record)) out = executionFailure("log-write");
  for (const line of out.lines) console.log(line);
  process.exitCode = out.code;
}

main();
