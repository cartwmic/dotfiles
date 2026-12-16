import { spawnSync } from "node:child_process";
import { appendFileSync, closeSync, constants, existsSync, fstatSync, fsyncSync, mkdirSync, openSync, readFileSync, realpathSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { amend, contractDigest, evaluate, freeze, ownerNone, render, verifyAmendChain } from "./kernel.ts";
import type { Contract, Delta, Evidence, OwnerSource, Target } from "./kernel.ts";
import { foldItems, parseStore, validateAmendRecord, validateContract, validateDeltas, validateEvidence, validateTarget } from "./validate.ts";
import type { Check } from "./validate.ts";
// R1 (rulings) imports: kept on their own lines so the parallel R2 change rebases cleanly.
import { createHash } from "node:crypto";
import { renameSync, unlinkSync } from "node:fs";
import { addRuling, addWaiver } from "./kernel.ts";
import type { Ruling, Waiver } from "./kernel.ts";

// The owner adapter, owner-answers.ts. cli.ts never imports it at the top: it is loaded only when a command is
// given --owner-answers (attachOwnerAdapter). A failed load is "import-failed" and the command says so.
type OwnerLoad = { ok: true; source: OwnerSource } | { ok: false; reason: string };
type OwnerAdapter = (path: string) => OwnerLoad;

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

// Inputs for one call. The command line fills this from the process. storeCall fills it per call.
// Nothing in it is read from or written to process state, so a call cannot leak into another.
type Env = Record<string, string | undefined>;
type Ctx = {
  argv: string[];
  env: Env;
  home: string;
  cwd: string;
  readStdin: () => Uint8Array;
  lock: { bin: string; ms: number } | null;
  ownerAdapter?: OwnerAdapter | "import-failed";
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

// The owner source for one call. No --owner-answers keeps every owner row unavailable, as before. With it, the
// adapter reads the file and decides each row. Called only after the mode check, so a bad mode never reads the file.
function ownerFrom(ctx: Ctx, f: Flags): OwnerSource {
  const path = f["--owner-answers"];
  if (path === undefined) return ownerNone();
  if (ctx.ownerAdapter === undefined || ctx.ownerAdapter === "import-failed") throw new StoreFailure("owner-adapter-load");
  const loaded = ctx.ownerAdapter(path);
  if (!loaded.ok) throw new BadInput("owner-answers-" + loaded.reason);
  return loaded.source;
}

// The evaluator checks individual evidence fields and reports unmet requirements (exit 1).
function doEvaluate(ctx: Ctx, f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const evidence = load(need(f, "evidence"));
  const target = load(need(f, "target"));
  must(validateContract(contract));
  must(validateEvidence(evidence));
  must(validateTarget(target));
  const result = evaluate(contract as Contract, evidence as Evidence[], target as Target, ownerFrom(ctx, f));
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

function doAmend(ctx: Ctx, f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const deltas = load(need(f, "deltas"));
  must(validateContract(contract));
  must(validateDeltas(deltas));
  const list = deltas as unknown[];
  const sha = contractDigest(contract as Contract);
  const owner = ownerFrom(ctx, f);
  let current = contract as Contract;
  const lines: string[] = [];
  let refused = 0;
  for (let i = 0; i < list.length; i = i + 1) {
    const delta = list[i] as Delta;
    const author = typeof delta?.author === "string" ? delta.author : "";
    const result = amend(current, delta, author, owner);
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
function doChain(ctx: Ctx, f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const records = load(need(f, "records"));
  const digest = need(f, "digest");
  must(validateContract(contract));
  if (!Array.isArray(records)) throw new BadInput("field=records reason=must be an array");
  for (const r of records) must(validateAmendRecord(r));
  const sha = contractDigest(contract as Contract);
  const result = verifyAmendChain(contract as Contract, digest, records, ownerFrom(ctx, f));
  if (result.ok) {
    return { code: 0, lines: ["ACCEPTED chain records=" + records.length + " digest=" + result.digest], verdict: "accepted", contractSha: sha, unmet: [] };
  }
  const lines = ["REFUSED chain index=" + result.index + " reason=" + result.reason];
  return { code: 1, lines, verdict: "refused", contractSha: sha, unmet: [] };
}

// --- R1: rulings ---
// `obl ruling add`: Main records an operational decision once. Tier 2 authority: the pinned Main thread, or Michael
// at a direct terminal with no agent-session marker set. It never uses the createdBy=user proof, so owner-answers.ts
// is not loaded for this command.
const CANONICAL_MAIN_THREAD_ID = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf";
const AGENT_SESSION_MARKERS = [
  "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_AGENT_SDK_VERSION", "CODEX_THREAD_ID",
  "CODEX_SANDBOX", "PI_SESSION_FILE", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "T3CODE_THREAD_ID",
  "COORDINATOR_SEAT", "T3_SEAT",
];
const RULING_FLAGS = ["--contract", "--id", "--text", "--reason", "--ref", "--out"];
const RULING_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]*$/;

function stateOpsDir(ctx: Ctx): string {
  if (ctx.env.XDG_STATE_HOME) return resolve(ctx.cwd, ctx.env.XDG_STATE_HOME, "agent-ops");
  return join(ctx.home, ".local", "state", "agent-ops");
}

// The pinned Main thread: the override file when it exists, else the canonical id. An unreadable or empty
// override returns "", which matches nothing (fail closed).
function pinnedMainThreadId(ctx: Ctx): string {
  const file = join(stateOpsDir(ctx), "main-thread-id");
  if (!existsSync(file)) return CANONICAL_MAIN_THREAD_ID;
  try {
    return readFileSync(file, "utf8").trim().replace(/^t3:/, "");
  } catch {
    return "";
  }
}

function authorizeRuling(ctx: Ctx): { ok: true; by: string } | { ok: false } {
  const seat = (ctx.env.COORDINATOR_SEAT || "").trim();
  const t3Seat = (ctx.env.T3_SEAT || "").trim();
  if ((seat !== "" && seat !== "main") || (t3Seat !== "" && t3Seat !== "main")) return { ok: false };
  const thread = (ctx.env.T3CODE_THREAD_ID || "").trim().replace(/^t3:/, "");
  if (thread !== "") {
    const pinned = pinnedMainThreadId(ctx);
    return pinned !== "" && thread === pinned ? { ok: true, by: "main:" + thread } : { ok: false };
  }
  for (const name of AGENT_SESSION_MARKERS) {
    if ((ctx.env[name] || "").trim() !== "") return { ok: false };
  }
  return { ok: true, by: "michael" };
}

// Writes next to the destination, then renames over it, so a reader never sees half a contract.
function writeAtomic(dest: string, text: string, failureName = "ruling-write"): void {
  const tmp = dest + "." + process.pid + ".tmp";
  try {
    writeFileSync(tmp, text, { flag: "wx" });
  } catch {
    throw new StoreFailure(failureName);
  }
  try {
    renameSync(tmp, dest);
  } catch {
    try {
      unlinkSync(tmp);
    } catch {
      // Already gone.
    }
    throw new StoreFailure(failureName);
  }
}

function doRuling(ctx: Ctx, rest: string[]): Outcome {
  if (rest[0] !== "add") throw new BadInput("bad-args");
  const f = flags(rest.slice(1));
  for (const key of Object.keys(f)) if (!RULING_FLAGS.includes(key)) throw new BadInput("bad-args");
  const id = need(f, "id");
  if (!RULING_ID.test(id)) throw new BadInput("field=id reason=bad-id");
  const text = need(f, "text");
  if (text.trim() === "") throw new BadInput("field=text reason=empty");
  const contractPath = resolve(ctx.cwd, need(f, "contract"));
  const outPath = f["--out"] === undefined ? contractPath : resolve(ctx.cwd, f["--out"]);
  const contract = load(contractPath);
  must(validateContract(contract));
  const sha = contractDigest(contract as Contract);
  const auth = authorizeRuling(ctx);
  if (!auth.ok) {
    return {
      code: 1, lines: ["REFUSED ruling=" + id + " reason=not-authorized"], verdict: "refused", contractSha: sha, unmet: [],
      meta: { subcmd: "add", ruling_id: id, reason: "not-authorized" },
    };
  }
  const ruling: Ruling = {
    id,
    text,
    text_sha256: createHash("sha256").update(text).digest("hex"),
    scope: "decision",
    by: auth.by,
    created_at: new Date().toISOString(),
    ...(f["--reason"] === undefined ? {} : { reason: f["--reason"] }),
    ...(f["--ref"] === undefined ? {} : { ref: f["--ref"] }),
  };
  const res = addRuling(contract as Contract, ruling);
  if (!res.ok) {
    return {
      code: 1, lines: ["REFUSED ruling=" + id + " reason=" + res.reason], verdict: "refused", contractSha: sha, unmet: [],
      meta: { subcmd: "add", ruling_id: id, ruling_by: auth.by, reason: res.reason },
    };
  }
  const newSha = contractDigest(res.contract);
  writeAtomic(outPath, JSON.stringify(res.contract, null, 2) + "\n");
  return {
    code: 0, lines: ["ACCEPTED ruling=" + id + " digest=" + newSha], verdict: "accepted", contractSha: newSha, unmet: [],
    meta: { subcmd: "add", ruling_id: id, ruling_by: auth.by },
  };
}
// --- end R1 ---

// --- R4: waivers ---
const WAIVE_FLAGS = ["--contract", "--row", "--head", "--reason", "--followup", "--owner-answers", "--owner-message", "--out"];

function doWaive(ctx: Ctx, f: Flags): Outcome {
  for (const key of Object.keys(f)) if (!WAIVE_FLAGS.includes(key)) throw new BadInput("bad-args");
  const contractArg = need(f, "contract");
  if (contractArg.trim() === "") throw new BadInput("field=contract reason=empty");
  const row = need(f, "row");
  if (row.trim() === "") throw new BadInput("field=row reason=empty");
  const head = need(f, "head");
  if (head.trim() === "") throw new BadInput("field=head reason=empty");
  const reason = need(f, "reason");
  if (reason.trim() === "") throw new BadInput("field=reason reason=empty");
  const followup = need(f, "followup");
  if (followup.trim() === "") throw new BadInput("field=followup reason=empty");
  if (f["--out"] !== undefined && f["--out"].trim() === "") throw new BadInput("field=out reason=empty");
  const contractPath = resolve(ctx.cwd, contractArg);
  const outPath = f["--out"] === undefined ? contractPath : resolve(ctx.cwd, f["--out"]);
  const contract = load(contractPath);
  must(validateContract(contract));
  const sha = contractDigest(contract as Contract);
  const waiver: Waiver = {
    row,
    head,
    reason,
    followup,
    owner_ref: f["--owner-message"] ?? "",
    author: "michael",
    utc: new Date().toISOString(),
  };
  const res = addWaiver(contract as Contract, waiver, ownerFrom(ctx, f));
  if (!res.ok) {
    return {
      code: 1,
      lines: ["REFUSED waive row=" + row + " reason=" + res.reason],
      verdict: "refused",
      contractSha: sha,
      unmet: [],
      meta: { head, row, followup, reason: res.reason },
    };
  }
  const newSha = contractDigest(res.contract);
  writeAtomic(outPath, JSON.stringify(res.contract, null, 2) + "\n", "waive-write");
  return {
    code: 0,
    lines: ["ACCEPTED waive row=" + row + " head=" + head + " digest=" + newSha],
    verdict: "accepted",
    contractSha: newSha,
    unmet: [],
    meta: { head, row, followup, owner_ref: waiver.owner_ref, waiver_by: "michael" },
  };
}
// --- end R4 ---

// Open items. The CLI owns this store: $XDG_STATE_HOME/agent-harness/obl-items.jsonl, one JSON record per
// line, append-only. The record rules and the fold live in validate.ts, shared with `store append`.
// `store init` is the only action that creates it, with a marker beside it. Readers never create or repair
// it. A missing, unreadable or corrupt store is an execution failure (exit 3), so it can never look like an
// empty list.

// Named store failures, printed as "EXECUTION-FAILURE <name>" with exit 3.
class StoreFailure extends Error {}

function stateDir(ctx: Ctx): string {
  if (ctx.env.XDG_STATE_HOME) return resolve(ctx.cwd, ctx.env.XDG_STATE_HOME, "agent-harness");
  return join(ctx.home, ".local", "state", "agent-harness");
}

function itemsPath(ctx: Ctx): string {
  return join(stateDir(ctx), "obl-items.jsonl");
}

function markerPath(ctx: Ctx): string {
  return join(stateDir(ctx), "obl-items.installed");
}

// Explicit first install. The marker is written before the store, so a store lost later reads as
// store-missing, never as a fresh empty one. Existing files are refused, never overwritten.
function storeInit(ctx: Ctx): Outcome {
  if (existsSync(markerPath(ctx)) || existsSync(itemsPath(ctx))) {
    return { code: 1, lines: ["REFUSED store-init reason=already-installed"], verdict: "refused", contractSha: "", unmet: [] };
  }
  try {
    mkdirSync(stateDir(ctx), { recursive: true, mode: 0o700 });
    writeFileSync(markerPath(ctx), "installed " + new Date().toISOString() + "\n", { flag: "wx", mode: 0o600 });
    writeFileSync(itemsPath(ctx), "", { flag: "wx", mode: 0o600 });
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

function storeAccess(ctx: Ctx, append: boolean): Outcome {
  let next: unknown;
  if (append) {
    try {
      next = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(ctx.readStdin()));
    } catch {
      throw new BadInput("bad-json");
    }
  }
  let fd: number;
  try {
    const flags = append ? constants.O_RDWR | constants.O_APPEND : constants.O_RDONLY;
    fd = openSync(itemsPath(ctx), flags | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  } catch (e) {
    throw new StoreFailure((e as NodeJS.ErrnoException).code === "ENOENT" ? "store-missing" : "store-unreadable");
  }
  try {
    if (!fstatSync(fd).isFile()) throw new StoreFailure("store-unreadable");
    const lock = lockCommand(append);
    const lockStart = performance.now();
    const locked = spawnSync(lock.bin, lock.args, {
      stdio: ["ignore", "ignore", "ignore", fd], timeout: 5000, env: ctx.env, cwd: ctx.cwd,
    });
    ctx.lock = { bin: lock.bin, ms: performance.now() - lockStart };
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

// Context renderer (obl render-context). One formatter for the text injected into builder, check-in and reviewer
// prompts: Owner Intent verbatim, then the rulings, then the waivers for --head. It reads only the files it is
// given. It never reads the store, the contract or the owner answers. Every ruling and waiver field is checked
// here, and each field is kept to one line, so a ruling cannot start a heading of its own.
type ContextRuling = Pick<Ruling, "text"> & Partial<Pick<Ruling, "id" | "by" | "created_at">>;
type ContextWaiver = { row: string; head: string; reason: string; followup: string; author?: string; utc?: string };

const CONTEXT_FLAGS = ["--intent", "--intent-label", "--rulings", "--waivers", "--head"];
const CONTEXT_DEFAULT_LABEL = "verbatim — takes precedence";

// Line breaks become one space, and the ends are trimmed.
function oneLine(s: string): string {
  return s.replace(/(\r\n|\r|\n|\u2028|\u2029)+/g, " ").trim();
}

function plainObject(v: unknown, field: string): Record<string, unknown> {
  if (typeof v !== "object" || v === null || Array.isArray(v)) throw new BadInput("field=" + field + " reason=must be an object");
  return v as Record<string, unknown>;
}

function nonEmptyText(v: unknown, field: string): void {
  if (typeof v !== "string" || v.trim() === "") throw new BadInput("field=" + field + " reason=must be a nonempty string");
}

function optionalText(v: unknown, field: string): void {
  if (v !== undefined && typeof v !== "string") throw new BadInput("field=" + field + " reason=must be a string when present");
}

function validateRulings(list: unknown): ContextRuling[] {
  if (!Array.isArray(list)) throw new BadInput("field=rulings reason=must be an array");
  list.forEach((item: unknown, i: number) => {
    const at = "rulings[" + i + "]";
    const o = plainObject(item, at);
    nonEmptyText(o.text, at + ".text");
    optionalText(o.id, at + ".id");
    optionalText(o.by, at + ".by");
    optionalText(o.created_at, at + ".created_at");
  });
  return list as ContextRuling[];
}

function validateWaivers(list: unknown): ContextWaiver[] {
  if (!Array.isArray(list)) throw new BadInput("field=waivers reason=must be an array");
  list.forEach((item: unknown, i: number) => {
    const at = "waivers[" + i + "]";
    const o = plainObject(item, at);
    nonEmptyText(o.row, at + ".row");
    nonEmptyText(o.head, at + ".head");
    nonEmptyText(o.reason, at + ".reason");
    nonEmptyText(o.followup, at + ".followup");
    optionalText(o.author, at + ".author");
    optionalText(o.utc, at + ".utc");
  });
  return list as ContextWaiver[];
}

// " (by <author>, <utc>)", with whichever part is present, or nothing when neither is.
function attribution(author: string | undefined, utc: string | undefined): string {
  const by = author === undefined || oneLine(author) === "" ? "" : "by " + oneLine(author);
  const when = utc === undefined ? "" : oneLine(utc);
  const parts = [by, when].filter((p) => p !== "");
  return parts.length === 0 ? "" : " (" + parts.join(", ") + ")";
}

function rulingLine(r: ContextRuling): string {
  const id = r.id === undefined || oneLine(r.id) === "" ? "" : "[" + oneLine(r.id) + "] ";
  return "- " + id + oneLine(r.text) + attribution(r.by, r.created_at);
}

function waiverLine(w: ContextWaiver): string {
  return "- row=" + oneLine(w.row) + " head=" + oneLine(w.head) + " reason=" + oneLine(w.reason) +
    " followup=" + oneLine(w.followup) + attribution(w.author, w.utc);
}

// With --head, only the waivers for that commit. Without it, every waiver, each with its pinned head printed.
function pinnedWaivers(waivers: ContextWaiver[], head: string | undefined): ContextWaiver[] {
  return head === undefined ? waivers : waivers.filter((w) => w.head.trim() === head);
}

// Pure. Sections are joined by one blank line. Owner Intent comes first, exactly as the file gave it.
function renderContext(intent: string, label: string | undefined, rulings: ContextRuling[], waivers: ContextWaiver[], head: string | undefined): string {
  const sections: string[] = [];
  if (intent.trim() === "") sections.push("## Owner Intent\n(no Owner Intent given)");
  else sections.push("## Owner Intent (" + (label ?? CONTEXT_DEFAULT_LABEL) + ")\n" + intent);
  if (rulings.length > 0) {
    sections.push(["## Rulings (operational decisions — do not fail on ruled items)", ...rulings.map(rulingLine)].join("\n"));
  }
  const active = pinnedWaivers(waivers, head);
  if (active.length > 0) {
    sections.push(["## Waivers (owner-approved, pinned to one row and one commit)", ...active.map(waiverLine)].join("\n"));
  }
  return sections.join("\n\n");
}

function readText(path: string): string {
  try {
    return readFileSync(path, "utf8");
  } catch {
    throw new BadInput("no-file");
  }
}

function doRenderContext(f: Flags): Outcome {
  for (const key of Object.keys(f)) if (!CONTEXT_FLAGS.includes(key)) throw new BadInput("bad-args");
  const intent = readText(need(f, "intent"));
  let label: string | undefined;
  if (f["--intent-label"] !== undefined) {
    label = oneLine(f["--intent-label"]);
    if (label === "") throw new BadInput("field=intent-label reason=must be a nonempty string");
  }
  let head: string | undefined;
  if (f["--head"] !== undefined) {
    head = f["--head"].trim();
    if (head === "") throw new BadInput("field=head reason=must be a nonempty string");
  }
  const rulings: ContextRuling[] = f["--rulings"] === undefined ? [] : validateRulings(load(f["--rulings"]));
  const waivers: ContextWaiver[] = f["--waivers"] === undefined ? [] : validateWaivers(load(f["--waivers"]));
  const rendered = renderContext(intent, label, rulings, waivers, head);
  return {
    code: 0,
    lines: rendered.split("\n"),
    verdict: "rendered",
    contractSha: "",
    unmet: [],
    meta: { head: head ?? null, rulings: rulings.length, waivers_rendered: pinnedWaivers(waivers, head).length },
  };
}

// OBLIGATIONS_MODE: unset means enforce. Only enforce and report are known. Any other value, even empty,
// is an execution failure before any input is read. The exit codes do not depend on the mode; the
// workflows decide what a refusal does. The mode is written to the log line.
function resolveMode(ctx: Ctx): string | undefined {
  const raw = ctx.env.OBLIGATIONS_MODE;
  if (raw === undefined) return "enforce";
  return raw === "enforce" || raw === "report" ? raw : undefined;
}

function run(ctx: Ctx, cmd: string, rest: string[]): Outcome {
  if (cmd === "open") {
    if (rest.length !== 1 || rest[0] !== "--json") throw new BadInput("bad-args");
    return storeAccess(ctx, false);
  }
  if (cmd === "store") {
    if (rest.length === 1 && rest[0] === "append") return storeAccess(ctx, true);
    if (rest.length !== 1 || rest[0] !== "init") throw new BadInput("bad-args");
    return storeInit(ctx);
  }
  if (cmd === "ruling") return doRuling(ctx, rest);
  const f = flags(rest);
  if (cmd === "render-context") return doRenderContext(f);
  if (cmd === "waive") return doWaive(ctx, f);
  if (cmd === "evaluate") return doEvaluate(ctx, f);
  if (cmd === "freeze") return doFreeze(f);
  if (cmd === "amend") return doAmend(ctx, f);
  if (cmd === "chain") return doChain(ctx, f);
  throw new BadInput("unknown-cmd");
}

// The log is the file at OBL_LOG, else the state directory's obl.jsonl. A relative OBL_LOG resolves
// against the call's cwd. The default is the same file the state directory holds.
function logPath(ctx: Ctx): string {
  if (ctx.env.OBL_LOG) return resolve(ctx.cwd, ctx.env.OBL_LOG);
  return join(stateDir(ctx), "obl.jsonl");
}

// Any failure to write the log is a failed write. The caller turns it into an execution failure.
function writeLog(ctx: Ctx, record: Record<string, unknown>): boolean {
  const path = logPath(ctx);
  const line = JSON.stringify(record) + "\n";
  try {
    // A log override must never turn a read or refusal into a store append.
    if (ctx.env.OBL_LOG) {
      for (const protectedPath of [itemsPath(ctx), markerPath(ctx)]) {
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
function envText(ctx: Ctx, name: string): string | null {
  const v = ctx.env[name];
  return v === undefined || v === "" ? null : v;
}

function envRound(ctx: Ctx): number | null {
  const v = ctx.env.OBL_ROUND;
  return v !== undefined && /^[0-9]+$/.test(v) ? Number(v) : null;
}

// One call from start to log row. The command line and storeCall both run this.
function execute(ctx: Ctx): Outcome {
  const started = Date.now();
  const cmd = ctx.argv[0] ?? "";
  const mode = resolveMode(ctx);
  let out: Outcome;
  let crashed = false;
  if (mode === undefined) {
    out = executionFailure("mode-unknown");
  } else {
    try {
      out = run(ctx, cmd, ctx.argv.slice(1));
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
    run_id: envText(ctx, "OBL_RUN_ID"),
    action_id: envText(ctx, "OBL_ACTION_ID"),
    stage: envText(ctx, "OBL_STAGE"),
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
    round: envRound(ctx),
    duration_ms: duration,
    // Time to first useful proof starts at the caller's run, which one CLI call cannot see. The caller sets it.
    first_useful_proof_ms: null,
    ...out.meta,
  };
  if (!writeLog(ctx, record)) out = executionFailure("log-write");
  return out;
}

// Store operation for the test helper, one call at a time. It takes its whole input per call and changes no
// process state. It runs the same flow as the command line for `store` and `open` only: the same checks, the
// same real lock process, the same log row. Production never calls it. Argument and path errors throw before
// anything runs or logs, so the caller can still fall back to a real launch.
export type StoreCall = {
  argv: string[];
  stdin: Uint8Array;
  env: Env;
  home: string;
  cwd: string;
};
export type StoreResult = {
  code: number;
  stdout: string;
  stderr: string;
  lock: { bin: string; ms: number } | null;
};

export function storeCall(i: StoreCall): StoreResult {
  if (i.argv[0] !== "store" && i.argv[0] !== "open") throw new Error("storeCall: not a store operation");
  if (!isAbsolute(i.home) || !isAbsolute(i.cwd)) throw new Error("storeCall: home and cwd must be absolute");
  const ctx: Ctx = { argv: [...i.argv], env: { ...i.env }, home: i.home, cwd: i.cwd, readStdin: () => i.stdin, lock: null };
  const out = execute(ctx);
  return { code: out.code, stdout: out.lines.map((l) => l + "\n").join(""), stderr: "", lock: ctx.lock };
}

// Loads the owner adapter only for evaluate, amend or chain with --owner-answers, and only with a valid mode. The
// import is dynamic so every other call, including storeCall's, never loads owner-answers.ts. A failed import is
// recorded, and the command then fails with owner-adapter-load when it needs the adapter.
async function attachOwnerAdapter(ctx: Ctx): Promise<void> {
  if (resolveMode(ctx) === undefined) return;
  const cmd = ctx.argv[0] ?? "";
  if (cmd !== "evaluate" && cmd !== "amend" && cmd !== "chain" && cmd !== "waive") return;
  let f: Flags;
  try {
    f = flags(ctx.argv.slice(1));
  } catch {
    return; // bad args: execute reports them
  }
  if (f["--owner-answers"] === undefined) return;
  try {
    const mod = await import("./owner-answers.ts");
    ctx.ownerAdapter = mod.loadOwnerAnswers;
  } catch {
    ctx.ownerAdapter = "import-failed";
  }
}

async function main(): Promise<void> {
  const ctx: Ctx = {
    argv: process.argv.slice(2),
    env: process.env,
    home: homedir(),
    cwd: process.cwd(),
    readStdin: () => readFileSync(0),
    lock: null,
  };
  await attachOwnerAdapter(ctx);
  const out = execute(ctx);
  for (const line of out.lines) console.log(line);
  process.exitCode = out.code;
}

// Same file by real path, so a symlinked launcher still runs the command. If a path cannot be resolved,
// compare the resolved paths instead, so the command still runs.
function sameFile(a: string, b: string): boolean {
  try {
    return realpathSync(a) === realpathSync(b);
  } catch {
    return resolve(a) === resolve(b);
  }
}

// Importing this file runs nothing. Only the entry point runs the command.
const entry = process.argv[1];
if (entry && sameFile(entry, fileURLToPath(import.meta.url))) {
  main().catch(() => {
    console.log("EXECUTION-FAILURE exception");
    process.exitCode = 3;
  });
}
