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
import { createHash, randomBytes } from "node:crypto";
import { linkSync, lstatSync, readdirSync, renameSync, unlinkSync } from "node:fs";
import { basename, relative } from "node:path";
import { addRuling, addWaiver, standingNone } from "./kernel.ts";
import type { AmendRecord, Ruling, StandingSource, Waiver } from "./kernel.ts";
import { acquireFdLockSync } from "./flock.ts";
import {
  canonicalGrantTerms,
  foldHolds,
  foldRevocations,
  formatGrantCardText,
  revocationEntryDigest,
  verifyGrantCreation,
  verifyHistoricalProvenance,
} from "./standing.ts";
import type { HoldEntry, RevocationEntry, VerifiedGrant } from "./standing.ts";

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
type GrantVerifier = (
  grantsDirPath: string,
  grantId: string,
  homeDir?: string,
) => { ok: true; grant: VerifiedGrant } | { ok: false; reason: string };
type Ctx = {
  argv: string[];
  env: Env;
  home: string;
  cwd: string;
  readStdin: () => Uint8Array;
  lock: { bin: string; ms: number } | null;
  ownerAdapter?: OwnerAdapter | "import-failed";
  grantVerifier?: GrantVerifier | "import-failed";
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
  const standing = standingFrom(ctx, f, target as Target);
  const result = evaluate(contract as Contract, evidence as Evidence[], target as Target, ownerFrom(ctx, f), standing);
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

// Authenticated amendment chains, host acceptance ledger, and safe chain attachment.
const DIGEST_HEX = /^[0-9a-f]{64}$/;
const CHAIN_FLAGS = ["--contract", "--digest", "--records", "--owner-answers", "--out", "--attach", "--head", "--source"];
const RULING_LEDGER_KEYS = ["schema", "utc", "run_id", "root_digest", "source", "intent_sha", "index", "prev_digest", "digest", "type", "actor", "id"];
const WAIVE_LEDGER_KEYS = ["schema", "utc", "run_id", "root_digest", "source", "intent_sha", "index", "prev_digest", "digest", "type", "actor", "row", "head", "owner_ref", "card_ref"];

type LedgerRulingEntry = {
  schema: 1;
  utc: string;
  run_id: string | null;
  root_digest: string;
  source: string;
  intent_sha: string | null;
  index: number;
  prev_digest: string;
  digest: string;
  type: "ruling";
  actor: string;
  id: string;
};

type LedgerWaiveEntry = {
  schema: 1;
  utc: string;
  run_id: string | null;
  root_digest: string;
  source: string;
  intent_sha: string | null;
  index: number;
  prev_digest: string;
  digest: string;
  type: "waive";
  actor: "michael";
  row: string;
  head: string;
  owner_ref: string;
  card_ref: string;
};

type LedgerEntry = LedgerRulingEntry | LedgerWaiveEntry;

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function isExactToken(v: unknown): v is string {
  return typeof v === "string" && v !== "" && v.trim() === v && !/\s/.test(v);
}

function isRulingActor(v: unknown): v is string {
  return v === "michael" || (typeof v === "string" && v.startsWith("main:") && v.length > 5 && !/\s/.test(v));
}

function chainsDir(ctx: Ctx): string {
  return join(stateDir(ctx), "obl-chains");
}

function chainLedgerKey(source: string, rootDigest: string): string {
  return createHash("sha256").update(JSON.stringify([source, rootDigest])).digest("hex");
}

function chainLedgerPath(ctx: Ctx, source: string, rootDigest: string): string {
  return join(chainsDir(ctx), chainLedgerKey(source, rootDigest) + ".jsonl");
}

function contractIntentSha(c: Contract): string | null {
  const row = c.rows.find((r) => r.id === "owner-intent" && r.scope === "owner");
  return row && typeof row.text_sha256 === "string" ? row.text_sha256 : null;
}

function resolveReal(p: string): string {
  const abs = resolve(p);
  try {
    return realpathSync(abs);
  } catch {
    try {
      return join(realpathSync(dirname(abs)), basename(abs));
    } catch {
      return abs;
    }
  }
}

function sameRealPath(a: string, b: string): boolean {
  return resolveReal(a) === resolveReal(b);
}

function isInsideDir(targetPath: string, dirPath: string): boolean {
  const rel = relative(resolve(dirPath), resolve(targetPath));
  if (rel === "" || (!rel.startsWith("..") && !isAbsolute(rel))) return true;
  const realRel = relative(resolveReal(dirPath), resolveReal(targetPath));
  return realRel === "" || (!realRel.startsWith("..") && !isAbsolute(realRel));
}

function isProtectedStatePath(ctx: Ctx, targetPath: string): boolean {
  if (isInsideDir(targetPath, chainsDir(ctx))) return true;
  if (isInsideDir(targetPath, grantsDir(ctx))) return true;
  if (sameRealPath(targetPath, itemsPath(ctx)) || sameRealPath(targetPath, markerPath(ctx))) return true;
  return sameRealPath(dirname(resolve(targetPath)), stateDir(ctx)) && basename(resolve(targetPath)).startsWith("obl-items.");
}

function grantsDir(ctx: Ctx): string {
  return join(stateDir(ctx), "obl-grants");
}

function grantsLockFile(ctx: Ctx): string {
  return join(grantsDir(ctx), "lock");
}

function standingFrom(ctx: Ctx, f: Flags, t: Target): StandingSource {
  const locatorPath = f["--standing-proof"];
  if (locatorPath === undefined) return standingNone();
  let loc: unknown;
  try {
    loc = JSON.parse(readFileSync(locatorPath, "utf8"));
  } catch {
    return { verify: () => "unavailable" };
  }
  if (!isPlainObject(loc)) return { verify: () => "unverified" };
  const standingRef = typeof loc.standingRef === "string" ? loc.standingRef : "";
  const workflowId = typeof loc.workflowId === "string" ? loc.workflowId : "";
  const decisionInstance = typeof loc.decisionInstance === "string" ? loc.decisionInstance : "";
  const decisionKind = loc.decisionKind;
  const recordCompletedAt = typeof loc.recordCompletedAt === "string" ? loc.recordCompletedAt : "";
  if (
    !standingRef ||
    !workflowId ||
    !decisionInstance ||
    decisionInstance.includes("/") ||
    decisionInstance.includes("\\") ||
    decisionInstance.includes("..") ||
    (decisionKind !== "approve-plan" && decisionKind !== "approve-adopt-intent") ||
    !recordCompletedAt
  ) {
    return { verify: () => "unverified" };
  }
  const gDir = grantsDir(ctx);
  let outerLock: ReturnType<typeof acquireFdLockSync>;
  try {
    outerLock = acquireFdLockSync(grantsLockFile(ctx), false);
  } catch {
    return { verify: () => "unavailable" };
  }
  try {
    const decPath = join(gDir, "decisions", `${decisionInstance}.json`);
    if (!existsSync(decPath)) return { verify: () => "unverified" };
    let dec: Record<string, unknown>;
    try {
      dec = JSON.parse(readFileSync(decPath, "utf8")) as Record<string, unknown>;
    } catch {
      return { verify: () => "unverified" };
    }
    if (
      dec.path !== "standing-approved" ||
      dec.decisionInstance !== decisionInstance ||
      dec.workflowRunId !== workflowId ||
      dec.decisionKind !== decisionKind ||
      typeof dec.grantId !== "string" ||
      typeof dec.grantDigest !== "string" ||
      typeof dec.authorizedAtUtc !== "string"
    ) {
      return { verify: () => "unverified" };
    }
    if (typeof ctx.grantVerifier !== "function") return { verify: () => "unavailable" };
    const verifiedOnDisk = ctx.grantVerifier(gDir, dec.grantId, ctx.home);
    if (!verifiedOnDisk.ok) return { verify: () => "unverified" };
    const grant = verifiedOnDisk.grant;
    if (grant.grantId !== dec.grantId || grant.digest !== dec.grantDigest) {
      return { verify: () => "unverified" };
    }
    let revText: string | null = null;
    try {
      revText = readFileSync(join(gDir, "revocations.jsonl"), "utf8");
    } catch {
      revText = null;
    }
    let holdsText: string | null = null;
    try {
      holdsText = readFileSync(join(gDir, "holds.jsonl"), "utf8");
    } catch {
      holdsText = null;
    }
    const prov = verifyHistoricalProvenance({
      grant,
      authorizedAtUtc: dec.authorizedAtUtc,
      recordCompletedAtUtc: recordCompletedAt,
      revocationsText: revText,
      holdsText,
      decisionInstance,
      workflowRunId: workflowId,
      decisionKind,
    });
    if (!prov.ok) return { verify: () => "unverified" };
    return {
      verify: (ref, binding) => {
        if (ref !== standingRef || ref !== decisionInstance || binding.row !== "owner-intent") return "unverified";
        if (binding.head !== t.head || binding.tree !== t.tree || binding.base !== t.base) return "unverified";
        return "verified";
      },
    };
  } finally {
    outerLock.releaseOnce();
  }
}

function assertWritableOutputPath(ctx: Ctx, outPath: string, ...inputs: string[]): void {
  if (isProtectedStatePath(ctx, outPath)) throw new BadInput("field=out reason=protected-path");
  for (const inp of inputs) {
    if (sameRealPath(outPath, inp)) throw new BadInput("field=out reason=collides-with-input");
  }
}

function parseSourceFlag(f: Flags): string {
  const source = need(f, "source");
  if (!isExactToken(source)) throw new BadInput("field=source reason=bad-source");
  return source;
}

function parseDigestFlag(f: Flags, name = "digest"): string {
  const digest = need(f, name);
  if (!DIGEST_HEX.test(digest)) throw new BadInput("field=" + name + " reason=bad-digest");
  return digest;
}

function readChainRecords(path: string): AmendRecord[] {
  const raw = load(path);
  if (!Array.isArray(raw)) throw new BadInput("field=records reason=must be an array");
  for (const r of raw) must(validateAmendRecord(r));
  return raw as AmendRecord[];
}

type LedgerParseResult =
  | { ok: true; entries: LedgerEntry[] }
  | { ok: false; kind: "corrupt" }
  | { ok: false; kind: "mismatch"; index: number };

function hasExactKeys(obj: Record<string, unknown>, allowed: string[]): boolean {
  const keys = Object.keys(obj);
  return keys.length === allowed.length && allowed.every((k) => Object.hasOwn(obj, k));
}

function parseLedgerText(text: string, source: string, rootDigest: string, intentSha: string | null): LedgerParseResult {
  const parsed = parseStore(text);
  if (!parsed.ok) return { ok: false, kind: "corrupt" };
  const entries: LedgerEntry[] = [];
  for (let i = 0; i < parsed.records.length; i = i + 1) {
    const raw = parsed.records[i];
    if (!isPlainObject(raw)) return { ok: false, kind: "corrupt" };
    if (raw.schema !== 1 || typeof raw.utc !== "string" || raw.utc === "") return { ok: false, kind: "corrupt" };
    if (raw.run_id !== null && typeof raw.run_id !== "string") return { ok: false, kind: "corrupt" };
    if (typeof raw.root_digest !== "string" || typeof raw.source !== "string") return { ok: false, kind: "corrupt" };
    if (raw.intent_sha !== null && typeof raw.intent_sha !== "string") return { ok: false, kind: "corrupt" };
    if (!Number.isInteger(raw.index) || raw.index !== i) return { ok: false, kind: "corrupt" };
    if (typeof raw.prev_digest !== "string" || !DIGEST_HEX.test(raw.prev_digest)) return { ok: false, kind: "corrupt" };
    if (typeof raw.digest !== "string" || !DIGEST_HEX.test(raw.digest)) return { ok: false, kind: "corrupt" };
    if (raw.source !== source || raw.root_digest !== rootDigest || raw.intent_sha !== intentSha) {
      return { ok: false, kind: "mismatch", index: i };
    }
    const expectedPrev = i === 0 ? rootDigest : entries[i - 1].digest;
    if (raw.prev_digest !== expectedPrev) return { ok: false, kind: "corrupt" };
    if (raw.type === "ruling") {
      if (!hasExactKeys(raw, RULING_LEDGER_KEYS) || !isRulingActor(raw.actor)) return { ok: false, kind: "corrupt" };
      if (typeof raw.id !== "string" || !RULING_ID.test(raw.id)) return { ok: false, kind: "corrupt" };
      entries.push(raw as unknown as LedgerRulingEntry);
    } else if (raw.type === "waive") {
      if (
        !hasExactKeys(raw, WAIVE_LEDGER_KEYS) ||
        raw.actor !== "michael" ||
        !isExactToken(raw.row) ||
        !isExactToken(raw.head) ||
        !isExactToken(raw.owner_ref) ||
        !isExactToken(raw.card_ref)
      ) {
        return { ok: false, kind: "corrupt" };
      }
      entries.push(raw as unknown as LedgerWaiveEntry);
    } else {
      return { ok: false, kind: "corrupt" };
    }
  }
  return { ok: true, entries };
}

function acquireFlock(ctx: Ctx, fd: number, write: boolean): void {
  const lock = lockCommand(write);
  const lockStart = performance.now();
  const locked = spawnSync(lock.bin, lock.args, {
    stdio: ["ignore", "ignore", "ignore", fd], timeout: 5000, env: ctx.env, cwd: ctx.cwd,
  });
  ctx.lock = { bin: lock.bin, ms: performance.now() - lockStart };
  if (locked.status !== 0) throw new StoreFailure("chain-lock");
}

function readLedgerLocked(
  ctx: Ctx,
  source: string,
  rootDigest: string,
  intentSha: string | null,
): { exists: boolean; entries: LedgerEntry[]; mismatchIndex: number | null } {
  const file = chainLedgerPath(ctx, source, rootDigest);
  let fd: number;
  try {
    fd = openSync(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === "ENOENT") return { exists: false, entries: [], mismatchIndex: null };
    throw new StoreFailure("chain-ledger-unreadable");
  }
  try {
    if (!fstatSync(fd).isFile()) throw new StoreFailure("chain-ledger-unreadable");
    acquireFlock(ctx, fd, false);
    let text: string;
    try {
      text = new TextDecoder("utf-8", { fatal: true }).decode(readFileSync(fd));
    } catch {
      throw new StoreFailure("chain-ledger-corrupt");
    }
    const parsed = parseLedgerText(text, source, rootDigest, intentSha);
    if (!parsed.ok) {
      if (parsed.kind === "corrupt") throw new StoreFailure("chain-ledger-corrupt");
      return { exists: true, entries: [], mismatchIndex: parsed.index };
    }
    return { exists: true, entries: parsed.entries, mismatchIndex: null };
  } finally {
    closeSync(fd);
  }
}

function recordMatchesLedgerEntry(rec: AmendRecord, entry: LedgerEntry): { ok: true } | { ok: false; reason: string } {
  if ((rec.type !== "ruling" && rec.type !== "waive") || !isPlainObject(rec.delta) || rec.delta.op !== rec.type) {
    return { ok: false, reason: "disallowed-op" };
  }
  if (rec.prev_digest !== entry.prev_digest || rec.digest !== entry.digest || rec.type !== entry.type) {
    return { ok: false, reason: "chain-mismatch" };
  }
  if (rec.source !== entry.actor || rec.delta.author !== rec.source) {
    return { ok: false, reason: "chain-mismatch" };
  }
  if (entry.type === "ruling") {
    if (!isRulingActor(rec.source) || !isPlainObject(rec.delta.ruling)) return { ok: false, reason: "chain-mismatch" };
    if (rec.delta.ruling.by !== rec.source || rec.delta.ruling.id !== entry.id) return { ok: false, reason: "chain-mismatch" };
    return { ok: true };
  }
  if (rec.source !== "michael" || !isPlainObject(rec.delta.waiver)) return { ok: false, reason: "chain-mismatch" };
  const w = rec.delta.waiver;
  if (w.author !== "michael" || w.row !== entry.row || w.head !== entry.head || w.owner_ref !== entry.owner_ref) {
    return { ok: false, reason: "chain-mismatch" };
  }
  return { ok: true };
}

function recordsPrefixOfLedger(records: AmendRecord[], ledger: LedgerEntry[]): boolean {
  if (records.length > ledger.length) return false;
  for (let i = 0; i < records.length; i = i + 1) {
    if (!recordMatchesLedgerEntry(records[i], ledger[i]).ok) return false;
  }
  return true;
}

function writeTempSynced(dest: string, text: string, failureName: string): string {
  mkdirSync(dirname(dest), { recursive: true });
  const tmp = dest + "." + process.pid + "." + randomBytes(6).toString("hex") + ".tmp";
  let tmpFd: number;
  try {
    tmpFd = openSync(tmp, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o600);
  } catch {
    throw new StoreFailure(failureName);
  }
  try {
    writeFileSync(tmpFd, text);
    fsyncSync(tmpFd);
  } catch {
    closeSync(tmpFd);
    try {
      unlinkSync(tmp);
    } catch {
      // Ignore cleanup failure.
    }
    throw new StoreFailure(failureName);
  }
  closeSync(tmpFd);
  return tmp;
}

function commitExclusiveFile(tmp: string, dest: string, failureName: string): void {
  try {
    linkSync(tmp, dest);
    const dirFd = openSync(dirname(dest), constants.O_RDONLY);
    try {
      fsyncSync(dirFd);
    } finally {
      closeSync(dirFd);
    }
  } catch {
    throw new StoreFailure(failureName);
  }
  try {
    unlinkSync(tmp);
  } catch {
    // Non-fatal cleanup after atomic link+fsync commit.
  }
}

type ChainAppendStep =
  | { ok: false; reason: string; extraMeta?: Record<string, unknown> }
  | {
    ok: true;
    nextContract: Contract;
    nextDigest: string;
    amendRecord: AmendRecord;
    ledgerEntry: LedgerEntry;
    lines: string[];
    meta: Record<string, unknown>;
  };

type ChainAppendSpec = {
  ctx: Ctx;
  f: Flags;
  operation: string;
  failureName: string;
  contractPath: string;
  frozen: Contract;
  owner: OwnerSource;
  refuseLine: (reason: string) => string;
  refuseMeta: (reason: string, rootDigest: string, source: string, priorDigest: string | null) => Record<string, unknown>;
  buildStep: (currentContract: Contract, tipDigest: string, nextIndex: number, intentSha: string | null) => ChainAppendStep;
};

function appendToChain(spec: ChainAppendSpec): Outcome {
  const { ctx, f, operation, failureName, contractPath, frozen, owner, refuseLine, refuseMeta, buildStep } = spec;
  const chainArg = need(f, "chain");
  if (chainArg.trim() === "") throw new BadInput("field=chain reason=empty");
  const chainPath = resolve(ctx.cwd, chainArg);
  const digest = parseDigestFlag(f);
  const source = parseSourceFlag(f);
  const expectedTip = f["--expected-tip"] === undefined ? undefined : parseDigestFlag(f, "expected-tip");
  let outPath: string | undefined;
  if (f["--out"] !== undefined) {
    if (f["--out"].trim() === "") throw new BadInput("field=out reason=empty");
    outPath = resolve(ctx.cwd, f["--out"]);
    assertWritableOutputPath(ctx, outPath, contractPath, chainPath);
  }
  assertWritableOutputPath(ctx, chainPath, contractPath);

  const rootDigest = contractDigest(frozen);
  if (rootDigest !== digest) {
    return {
      code: 1,
      lines: [refuseLine("frozen-digest-mismatch")],
      verdict: "refused",
      contractSha: rootDigest,
      unmet: [],
      meta: refuseMeta("frozen-digest-mismatch", rootDigest, source, null),
    };
  }
  const intentSha = contractIntentSha(frozen);
  let observedTip = rootDigest;
  if (existsSync(chainPath)) {
    const observed = readChainRecords(chainPath);
    if (observed.length > 0) observedTip = observed[observed.length - 1].digest;
  }

  try {
    mkdirSync(chainsDir(ctx), { recursive: true, mode: 0o700 });
    mkdirSync(grantsDir(ctx), { recursive: true, mode: 0o700 });
  } catch {
    throw new StoreFailure("chain-ledger-unwritable");
  }
  // Strict lock ordering: acquire outer `obl-grants/lock` FIRST before inner `obl-chains/<sha>.jsonl` lock
  // so first-amendment chain writes serialize cleanly with standing merge dispatch.
  let outerLock: ReturnType<typeof acquireFdLockSync>;
  try {
    outerLock = acquireFdLockSync(grantsLockFile(ctx), true);
  } catch {
    throw new StoreFailure("chain-lock");
  }
  const ledgerFile = chainLedgerPath(ctx, source, rootDigest);
  let fd: number;
  try {
    fd = openSync(ledgerFile, constants.O_RDWR | constants.O_APPEND | constants.O_CREAT | constants.O_NOFOLLOW, 0o600);
  } catch {
    outerLock.releaseOnce();
    throw new StoreFailure("chain-ledger-unwritable");
  }
  try {
    if (!fstatSync(fd).isFile()) throw new StoreFailure("chain-ledger-unwritable");
    acquireFlock(ctx, fd, true);
    let ledgerText: string;
    try {
      ledgerText = new TextDecoder("utf-8", { fatal: true }).decode(readFileSync(fd));
    } catch {
      throw new StoreFailure("chain-ledger-corrupt");
    }
    const parsedLedger = parseLedgerText(ledgerText, source, rootDigest, intentSha);
    if (!parsedLedger.ok) throw new StoreFailure("chain-ledger-corrupt");
    const ledger = parsedLedger.entries;
    const ledgerTip = ledger.length === 0 ? rootDigest : ledger[ledger.length - 1].digest;
    const existingRecords = existsSync(chainPath) ? readChainRecords(chainPath) : [];

    const refuse = (reason: string, extraMeta?: Record<string, unknown>): Outcome => ({
      code: 1,
      lines: [refuseLine(reason)],
      verdict: "refused",
      contractSha: ledgerTip,
      unmet: [],
      meta: { ...refuseMeta(reason, rootDigest, source, ledgerTip), ...extraMeta },
    });

    if (existingRecords.length === ledger.length && recordsPrefixOfLedger(existingRecords, ledger)) {
      if (observedTip !== ledgerTip) return refuse("stale-writer");
      if (expectedTip !== undefined && expectedTip !== ledgerTip) return refuse("stale-writer");
    } else if (existingRecords.length < ledger.length && recordsPrefixOfLedger(existingRecords, ledger)) {
      return refuse("stale-writer");
    } else {
      return refuse("chain-fork");
    }

    const replayed = verifyAmendChain(frozen, rootDigest, existingRecords, owner);
    if (!replayed.ok) return refuse(replayed.reason);
    if (replayed.digest !== ledgerTip) return refuse("chain-mismatch");

    const step = buildStep(replayed.contract, ledgerTip, ledger.length, intentSha);
    if (!step.ok) return refuse(step.reason, step.extraMeta);

    const nextChainText = JSON.stringify([...existingRecords, step.amendRecord], null, 2) + "\n";
    const tmp = writeTempSynced(chainPath, nextChainText, failureName);
    try {
      writeFileSync(fd, JSON.stringify(step.ledgerEntry) + "\n");
      fsyncSync(fd);
    } catch {
      try {
        unlinkSync(tmp);
      } catch {
        // Ignore cleanup failure.
      }
      throw new StoreFailure("chain-ledger-write");
    }
    try {
      renameSync(tmp, chainPath);
    } catch {
      try {
        unlinkSync(tmp);
      } catch {
        // Ignore cleanup failure.
      }
      throw new StoreFailure(failureName);
    }
    if (outPath !== undefined) {
      mkdirSync(dirname(outPath), { recursive: true });
      writeAtomic(outPath, JSON.stringify(step.nextContract, null, 2) + "\n", failureName);
    }
    return {
      code: 0,
      lines: step.lines,
      verdict: "accepted",
      contractSha: step.nextDigest,
      unmet: [],
      meta: {
        operation,
        chain_root: rootDigest,
        chain_source: source,
        prior_digest: ledgerTip,
        result_digest: step.nextDigest,
        ...step.meta,
      },
    };
  } finally {
    closeSync(fd);
    outerLock.releaseOnce();
  }
}

function sameOwnerRows(a: Contract, b: Contract): boolean {
  const oa = a.rows.filter((r) => r.scope === "owner");
  const ob = b.rows.filter((r) => r.scope === "owner");
  if (oa.length !== ob.length) return false;
  for (let i = 0; i < oa.length; i = i + 1) {
    if (
      oa[i].id !== ob[i].id ||
      oa[i].text_sha256 !== ob[i].text_sha256 ||
      oa[i].source !== ob[i].source ||
      oa[i].scope !== ob[i].scope ||
      JSON.stringify(oa[i].proof) !== JSON.stringify(ob[i].proof)
    ) {
      return false;
    }
  }
  return true;
}

// Replays a typed amendment chain from a frozen contract and the digest freeze printed.
function doChain(ctx: Ctx, f: Flags): Outcome {
  for (const key of Object.keys(f)) if (!CHAIN_FLAGS.includes(key)) throw new BadInput("bad-args");
  const isAuthenticated =
    f["--out"] !== undefined ||
    f["--attach"] !== undefined ||
    f["--head"] !== undefined ||
    f["--source"] !== undefined;
  if (!isAuthenticated) {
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

  if (f["--source"] === undefined) throw new BadInput("bad-args");
  if (f["--out"] === undefined && f["--attach"] === undefined) throw new BadInput("bad-args");
  if ((f["--attach"] !== undefined) !== (f["--head"] !== undefined)) throw new BadInput("bad-args");

  const contractArg = need(f, "contract");
  const recordsArg = need(f, "records");
  const digest = parseDigestFlag(f);
  const source = parseSourceFlag(f);
  const contractPath = resolve(ctx.cwd, contractArg);
  const recordsPath = resolve(ctx.cwd, recordsArg);

  let attachPath: string | undefined;
  let head: string | undefined;
  if (f["--attach"] !== undefined) {
    if (f["--attach"].trim() === "") throw new BadInput("field=attach reason=empty");
    attachPath = resolve(ctx.cwd, f["--attach"]);
    const h = need(f, "head");
    if (!isExactToken(h)) throw new BadInput("field=head reason=empty");
    head = h;
  }

  let outPath: string | undefined;
  if (f["--out"] !== undefined) {
    if (f["--out"].trim() === "") throw new BadInput("field=out reason=empty");
    outPath = resolve(ctx.cwd, f["--out"]);
    const inputs = attachPath === undefined ? [contractPath, recordsPath] : [contractPath, recordsPath, attachPath];
    assertWritableOutputPath(ctx, outPath, ...inputs);
  }

  const frozenRaw = load(contractPath);
  must(validateContract(frozenRaw));
  const frozen = frozenRaw as Contract;
  const records = readChainRecords(recordsPath);
  let live: Contract | undefined;
  if (attachPath !== undefined) {
    const liveRaw = load(attachPath);
    must(validateContract(liveRaw));
    live = liveRaw as Contract;
  }
  const owner = ownerFrom(ctx, f);
  const frozenSha = contractDigest(frozen);
  const op = attachPath !== undefined ? "chain-attach" : "chain-verify";

  const refuse = (index: number, reason: string): Outcome => ({
    code: 1,
    lines: ["REFUSED chain index=" + index + " reason=" + reason],
    verdict: "refused",
    contractSha: frozenSha,
    unmet: [],
    meta: {
      operation: op,
      head: head ?? null,
      chain_root: digest,
      chain_source: source,
      prior_digest: digest,
      result_digest: null,
      records: records.length,
      reason,
    },
  });

  if (frozenSha !== digest) return refuse(-1, "frozen-digest-mismatch");

  const intentSha = contractIntentSha(frozen);
  const ledgerState = readLedgerLocked(ctx, source, digest, intentSha);
  if (ledgerState.mismatchIndex !== null) return refuse(ledgerState.mismatchIndex, "chain-mismatch");
  const ledger = ledgerState.entries;

  if (records.length === 0) {
    if (ledger.length > 0) return refuse(0, "truncated-chain");
  } else {
    if (!ledgerState.exists || ledger.length === 0) return refuse(0, "untrusted-chain");
    if (records.length < ledger.length) return refuse(records.length, "truncated-chain");
    if (records.length > ledger.length) return refuse(ledger.length, "untrusted-chain");
    for (let i = 0; i < records.length; i = i + 1) {
      const m = recordMatchesLedgerEntry(records[i], ledger[i]);
      if (!m.ok) return refuse(i, m.reason);
    }
  }

  const replayed = verifyAmendChain(frozen, digest, records, owner);
  if (!replayed.ok) return refuse(replayed.index, replayed.reason);
  if (ledger.length > 0 && replayed.digest !== ledger[ledger.length - 1].digest) {
    return refuse(ledger.length - 1, "chain-mismatch");
  }

  let finalContract = replayed.contract;
  let finalDigest = replayed.digest;
  let waiversAttached = 0;
  let waiversInactive = 0;

  if (live !== undefined && head !== undefined) {
    if (!sameOwnerRows(frozen, live)) return refuse(-1, "unrelated-chain");
    if (ledger.length > 0 && ledger[0].intent_sha !== null && contractIntentSha(live) !== ledger[0].intent_sha) {
      return refuse(-1, "unrelated-chain");
    }
    if (
      (live.rulings !== undefined && (!Array.isArray(live.rulings) || live.rulings.length > 0)) ||
      (live.waivers !== undefined && (!Array.isArray(live.waivers) || live.waivers.length > 0))
    ) {
      return refuse(-1, "live-unverified-decisions");
    }
    let attached: Contract = { ...live, rulings: [], waivers: [] };
    for (let i = 0; i < records.length; i = i + 1) {
      const rec = records[i];
      const delta = rec.delta as Delta;
      if (rec.type === "ruling") {
        const res = addRuling(attached, delta.ruling);
        if (!res.ok) return refuse(i, res.reason);
        attached = res.contract;
      } else if (rec.type === "waive") {
        const w = delta.waiver as Waiver;
        if (w.head !== head) {
          waiversInactive = waiversInactive + 1;
        } else {
          const res = addWaiver(attached, w, owner);
          if (!res.ok) return refuse(i, res.reason);
          attached = res.contract;
          waiversAttached = waiversAttached + 1;
        }
      }
    }
    finalContract = attached;
    finalDigest = contractDigest(attached);
  }

  if (outPath !== undefined) {
    mkdirSync(dirname(outPath), { recursive: true });
    writeAtomic(outPath, JSON.stringify(finalContract, null, 2) + "\n", "chain-write");
  }
  return {
    code: 0,
    lines: ["ACCEPTED chain records=" + records.length + " digest=" + finalDigest],
    verdict: "accepted",
    contractSha: finalDigest,
    unmet: [],
    meta: {
      operation: op,
      head: head ?? null,
      chain_root: digest,
      chain_source: source,
      prior_digest: digest,
      result_digest: finalDigest,
      records: records.length,
      waivers_attached: waiversAttached,
      waivers_inactive: waiversInactive,
    },
  };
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
const RULING_FLAGS = ["--contract", "--id", "--text", "--reason", "--ref", "--out", "--chain", "--digest", "--source", "--expected-tip", "--owner-answers"];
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
  if (
    f["--chain"] === undefined &&
    (f["--digest"] !== undefined || f["--source"] !== undefined || f["--expected-tip"] !== undefined || f["--owner-answers"] !== undefined)
  ) {
    throw new BadInput("bad-args");
  }
  const id = need(f, "id");
  if (!RULING_ID.test(id)) throw new BadInput("field=id reason=bad-id");
  const text = need(f, "text");
  if (text.trim() === "") throw new BadInput("field=text reason=empty");
  const contractPath = resolve(ctx.cwd, need(f, "contract"));
  const contract = load(contractPath);
  must(validateContract(contract));
  const sha = contractDigest(contract as Contract);

  if (f["--chain"] !== undefined) {
    const chainArg = need(f, "chain");
    if (chainArg.trim() === "") throw new BadInput("field=chain reason=empty");
    const chainPath = resolve(ctx.cwd, chainArg);
    const digest = parseDigestFlag(f);
    const source = parseSourceFlag(f);
    if (f["--expected-tip"] !== undefined) parseDigestFlag(f, "expected-tip");
    if (f["--out"] !== undefined) {
      if (f["--out"].trim() === "") throw new BadInput("field=out reason=empty");
      assertWritableOutputPath(ctx, resolve(ctx.cwd, f["--out"]), contractPath, chainPath);
    }
    assertWritableOutputPath(ctx, chainPath, contractPath);
    if (sha !== digest) {
      return {
        code: 1,
        lines: ["REFUSED ruling=" + id + " reason=frozen-digest-mismatch"],
        verdict: "refused",
        contractSha: sha,
        unmet: [],
        meta: {
          subcmd: "add", operation: "ruling-add-chain", chain_root: sha, chain_source: source,
          prior_digest: null, result_digest: null, ruling_id: id, reason: "frozen-digest-mismatch",
        },
      };
    }
    const auth = authorizeRuling(ctx);
    if (!auth.ok) {
      return {
        code: 1,
        lines: ["REFUSED ruling=" + id + " reason=not-authorized"],
        verdict: "refused",
        contractSha: sha,
        unmet: [],
        meta: {
          subcmd: "add", operation: "ruling-add-chain", chain_root: sha, chain_source: source,
          prior_digest: null, result_digest: null, ruling_id: id, reason: "not-authorized",
        },
      };
    }
    const owner = ownerFrom(ctx, f);
    return appendToChain({
      ctx,
      f,
      operation: "ruling-add-chain",
      failureName: "ruling-write",
      contractPath,
      frozen: contract as Contract,
      owner,
      refuseLine: (reason) => "REFUSED ruling=" + id + " reason=" + reason,
      refuseMeta: (reason, rootDigest, chainSource, priorDigest) => ({
        subcmd: "add",
        operation: "ruling-add-chain",
        chain_root: rootDigest,
        chain_source: chainSource,
        prior_digest: priorDigest,
        result_digest: null,
        ruling_id: id,
        ruling_by: auth.by,
        reason,
      }),
      buildStep: (currentContract, tipDigest, index, intentSha) => {
        const utc = new Date().toISOString();
        const ruling: Ruling = {
          id,
          text,
          text_sha256: createHash("sha256").update(text).digest("hex"),
          scope: "decision",
          by: auth.by,
          created_at: utc,
          ...(f["--reason"] === undefined ? {} : { reason: f["--reason"] }),
          ...(f["--ref"] === undefined ? {} : { ref: f["--ref"] }),
        };
        const res = addRuling(currentContract, ruling);
        if (!res.ok) return { ok: false, reason: res.reason };
        const accepted = res.contract.rulings!.at(-1)!;
        const newSha = contractDigest(res.contract);
        return {
          ok: true,
          nextContract: res.contract,
          nextDigest: newSha,
          amendRecord: {
            prev_digest: tipDigest,
            digest: newSha,
            type: "ruling",
            source: auth.by,
            delta: { op: "ruling", author: auth.by, ruling: accepted },
          },
          ledgerEntry: {
            schema: 1,
            utc,
            run_id: envText(ctx, "OBL_RUN_ID"),
            root_digest: digest,
            source,
            intent_sha: intentSha,
            index,
            prev_digest: tipDigest,
            digest: newSha,
            type: "ruling",
            actor: auth.by,
            id,
          },
          lines: ["ACCEPTED ruling=" + id + " digest=" + newSha],
          meta: { subcmd: "add", ruling_id: id, ruling_by: auth.by },
        };
      },
    });
  }

  const outPath = f["--out"] === undefined ? contractPath : resolve(ctx.cwd, f["--out"]);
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
const WAIVE_FLAGS = ["--contract", "--row", "--head", "--reason", "--followup", "--owner-answers", "--owner-message", "--out", "--chain", "--digest", "--source", "--expected-tip"];

function resolveWaiverCardRef(answersPath: string | undefined, ownerMsgId: string): string | null {
  if (answersPath === undefined) return null;
  const doc = load(answersPath);
  if (!isPlainObject(doc) || doc.schema !== 1 || !Array.isArray(doc.answers)) return null;
  const matches: string[] = [];
  for (const row of doc.answers) {
    if (!isPlainObject(row) || !isPlainObject(row.ownerMessage)) continue;
    if (row.ownerMessage.id === ownerMsgId) {
      if (typeof row.ref !== "string" || !isExactToken(row.ref)) return null;
      matches.push(row.ref);
    }
  }
  return matches.length === 1 ? matches[0] : null;
}

function doWaive(ctx: Ctx, f: Flags): Outcome {
  for (const key of Object.keys(f)) if (!WAIVE_FLAGS.includes(key)) throw new BadInput("bad-args");
  if (
    f["--chain"] === undefined &&
    (f["--digest"] !== undefined || f["--source"] !== undefined || f["--expected-tip"] !== undefined)
  ) {
    throw new BadInput("bad-args");
  }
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
  const contract = load(contractPath);
  must(validateContract(contract));
  const sha = contractDigest(contract as Contract);

  if (f["--chain"] !== undefined) {
    const chainArg = need(f, "chain");
    if (chainArg.trim() === "") throw new BadInput("field=chain reason=empty");
    const chainPath = resolve(ctx.cwd, chainArg);
    const digest = parseDigestFlag(f);
    const source = parseSourceFlag(f);
    if (f["--expected-tip"] !== undefined) parseDigestFlag(f, "expected-tip");
    if (f["--out"] !== undefined) {
      assertWritableOutputPath(ctx, resolve(ctx.cwd, f["--out"]), contractPath, chainPath);
    }
    assertWritableOutputPath(ctx, chainPath, contractPath);
    if (sha !== digest) {
      return {
        code: 1,
        lines: ["REFUSED waive row=" + row + " reason=frozen-digest-mismatch"],
        verdict: "refused",
        contractSha: sha,
        unmet: [],
        meta: {
          operation: "waive-chain", head, row, followup, chain_root: sha, chain_source: source,
          prior_digest: null, result_digest: null, reason: "frozen-digest-mismatch",
        },
      };
    }
    const owner = ownerFrom(ctx, f);
    const answersPath = f["--owner-answers"] === undefined ? undefined : resolve(ctx.cwd, f["--owner-answers"]);
    return appendToChain({
      ctx,
      f,
      operation: "waive-chain",
      failureName: "waive-write",
      contractPath,
      frozen: contract as Contract,
      owner,
      refuseLine: (r) => "REFUSED waive row=" + row + " reason=" + r,
      refuseMeta: (r, rootDigest, chainSource, priorDigest) => ({
        operation: "waive-chain",
        head,
        row,
        followup,
        chain_root: rootDigest,
        chain_source: chainSource,
        prior_digest: priorDigest,
        result_digest: null,
        reason: r,
      }),
      buildStep: (currentContract, tipDigest, index, intentSha) => {
        const utc = new Date().toISOString();
        const waiver: Waiver = {
          row,
          head,
          reason,
          followup,
          owner_ref: f["--owner-message"] ?? "",
          author: "michael",
          utc,
        };
        const res = addWaiver(currentContract, waiver, owner);
        if (!res.ok) return { ok: false, reason: res.reason };
        const accepted = res.contract.waivers!.at(-1)!;
        const cardRef = resolveWaiverCardRef(answersPath, accepted.owner_ref);
        if (cardRef === null) return { ok: false, reason: "not-owner" };
        const newSha = contractDigest(res.contract);
        return {
          ok: true,
          nextContract: res.contract,
          nextDigest: newSha,
          amendRecord: {
            prev_digest: tipDigest,
            digest: newSha,
            type: "waive",
            source: "michael",
            delta: { op: "waive", author: "michael", waiver: accepted },
          },
          ledgerEntry: {
            schema: 1,
            utc,
            run_id: envText(ctx, "OBL_RUN_ID"),
            root_digest: digest,
            source,
            intent_sha: intentSha,
            index,
            prev_digest: tipDigest,
            digest: newSha,
            type: "waive",
            actor: "michael",
            row: accepted.row,
            head: accepted.head,
            owner_ref: accepted.owner_ref,
            card_ref: cardRef,
          },
          lines: ["ACCEPTED waive row=" + row + " head=" + head + " digest=" + newSha],
          meta: { head, row, followup, owner_ref: accepted.owner_ref, waiver_by: "michael" },
        };
      },
    });
  }

  const outPath = f["--out"] === undefined ? contractPath : resolve(ctx.cwd, f["--out"]);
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

const GRANT_HISTORIES = ["revocations.jsonl", "holds.jsonl", "consumed-messages.jsonl"] as const;

function isPreGrantDecisionDir(dirPath: string): boolean {
  let names: string[];
  try { names = readdirSync(dirPath); } catch { return false; }
  if (names.length === 0) return false;
  for (const name of names) {
    const p = join(dirPath, name);
    const st = name.endsWith(".json") ? lstatSync(p, { throwIfNoEntry: false }) : undefined;
    if (!st || !st.isFile()) return false;
    let doc: unknown;
    try { doc = JSON.parse(readFileSync(p, "utf8")); } catch { return false; }
    if (!isPlainObject(doc) || doc.schema !== 1 || (doc.path !== "human-only" && doc.path !== "blocked")) return false;
    if (doc.grantId != null || doc.grantDigest != null || doc.authorizedAtUtc != null) return false;
    const rc = doc.refusalContext;
    if (rc !== undefined && (!isPlainObject(rc) || rc.termsAvailable !== false || rc.grantId !== null || rc.grantDigest !== null || rc.terms !== null)) return false;
  }
  return true;
}

function ensureGrantsStoreLocked(gDir: string, bootstrap: boolean): void {
  const dirStat = lstatSync(gDir, { throwIfNoEntry: false });
  if (dirStat !== undefined && !dirStat.isDirectory()) throw new StoreFailure("grant-store-corrupt");
  const missing: string[] = [];
  for (const name of GRANT_HISTORIES) {
    const st = lstatSync(join(gDir, name), { throwIfNoEntry: false });
    if (st === undefined) missing.push(name);
    else if (!st.isFile()) throw new StoreFailure("grant-store-corrupt");
  }
  if (missing.length === 0) {
    if (bootstrap) {
      for (const sub of ["captures", "grants", "decisions"]) {
        const subPath = join(gDir, sub);
        const st = lstatSync(subPath, { throwIfNoEntry: false });
        if (st !== undefined && !st.isDirectory()) throw new StoreFailure("grant-store-corrupt");
        if (st === undefined) mkdirSync(subPath, { recursive: true, mode: 0o700 });
      }
    }
    return;
  }
  if (missing.length < GRANT_HISTORIES.length) {
    const r = missing[0] === "revocations.jsonl" ? "revocation-history-missing" : missing[0] === "holds.jsonl" ? "holds-history-missing" : "consumed-messages-missing";
    throw new StoreFailure(missing.length === 1 ? r : "grant-history-missing");
  }
  if (dirStat !== undefined) {
    for (const ent of readdirSync(gDir, { withFileTypes: true })) {
      if (ent.name === "lock") { if (!ent.isFile()) throw new StoreFailure("grant-store-corrupt"); }
      else if (!(ent.name === "decisions" && ent.isDirectory() && isPreGrantDecisionDir(join(gDir, "decisions")))) {
        throw new StoreFailure("grant-history-missing");
      }
    }
  }
  if (!bootstrap) return;
  mkdirSync(gDir, { recursive: true, mode: 0o700 });
  for (const sub of ["captures", "grants", "decisions"]) mkdirSync(join(gDir, sub), { recursive: true, mode: 0o700 });
  writeFileSync(join(gDir, "initialized"), "1\n", { flag: "wx", mode: 0o600 });
  for (const name of GRANT_HISTORIES) writeFileSync(join(gDir, name), "", { flag: "wx", mode: 0o600 });
}

function initGrantsFilesLocked(gDir: string): void {
  ensureGrantsStoreLocked(gDir, true);
}

function checkAllowedFlags(f: Flags, allowed: string[]): void {
  for (const key of Object.keys(f)) {
    if (!allowed.includes(key)) throw new BadInput("bad-args");
  }
}

function readConsumedMessageIds(gDir: string): Set<string> {
  const p = join(gDir, "consumed-messages.jsonl");
  let text: string;
  try {
    text = readFileSync(p, "utf8");
  } catch {
    throw new StoreFailure("consumed-messages-missing");
  }
  if (text === "") return new Set();
  if (!text.endsWith("\n")) throw new StoreFailure("consumed-messages-corrupt");
  const ids = new Set<string>();
  for (const line of text.slice(0, -1).split("\n")) {
    if (line === "") throw new StoreFailure("consumed-messages-corrupt");
    try {
      const row = JSON.parse(line) as { messageId?: unknown; grantId?: unknown };
      if (typeof row.messageId !== "string" || !row.messageId || typeof row.grantId !== "string" || !row.grantId) {
        throw new StoreFailure("consumed-messages-corrupt");
      }
      ids.add(row.messageId);
    } catch (e) {
      if (e instanceof StoreFailure) throw e;
      throw new StoreFailure("consumed-messages-corrupt");
    }
  }
  return ids;
}

function trustedGrantPaths(ctx: Ctx): { t3: string; ownerAnswersBin: string; store: string } {
  return {
    t3: join(ctx.home, ".local", "bin", "t3"),
    ownerAnswersBin: join(ctx.home, ".local", "bin", "owner-answers"),
    store: join(ctx.home, ".t3", "userdata", "statev2.sqlite"),
  };
}

function hasDuplicateGrantIdentity(
  gDir: string,
  grantId: string,
  ref: string,
  runId: string,
  waitId: string,
): boolean {
  const grantsSubdir = join(gDir, "grants");
  if (!existsSync(grantsSubdir)) return false;
  for (const name of readdirSync(grantsSubdir)) {
    if (!name.endsWith(".json")) continue;
    const otherId = name.slice(0, -".json".length);
    if (otherId === grantId) continue;
    try {
      const g = JSON.parse(readFileSync(join(grantsSubdir, name), "utf8")) as Partial<VerifiedGrant>;
      if (g.ref === ref || g.runId === runId || g.waitId === waitId || g.grantId === grantId) {
        return true;
      }
    } catch {
      return true;
    }
  }
  return false;
}

function doGrant(ctx: Ctx, rest: string[]): Outcome {
  const sub = rest[0] ?? "";
  const gDir = grantsDir(ctx);
  if (sub === "revoke") {
    let grantId = "";
    let explicitDigest = "";
    const args = rest.slice(1);
    if (args.length === 1 && !args[0].startsWith("--")) {
      grantId = args[0];
    } else {
      const f = flags(args);
      checkAllowedFlags(f, ["--id", "--digest"]);
      grantId = need(f, "id");
      if (f["--digest"] !== undefined) explicitDigest = f["--digest"];
    }
    if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(grantId)) throw new BadInput("field=id reason=bad-grant-id");
    const outer = acquireFdLockSync(grantsLockFile(ctx), true);
    try {
      initGrantsFilesLocked(gDir);
      const revPath = join(gDir, "revocations.jsonl");
      const revText = readFileSync(revPath, "utf8");
      const folded = foldRevocations(revText);
      if (!folded.ok) throw new StoreFailure(folded.reason);
      const existing = folded.byGrantId.get(grantId);
      if (existing) {
        return {
          code: 0,
          lines: [JSON.stringify({ ok: true, grantId, state: "revoked", alreadyRevoked: true, seq: existing.seq, utc: existing.utc, entryDigest: existing.entryDigest })],
          verdict: "revoked",
          contractSha: existing.digest,
          unmet: [],
          meta: { grant_id: grantId, already_revoked: true },
        };
      }
      let digest = explicitDigest;
      const grantPath = join(gDir, "grants", `${grantId}.json`);
      if (!digest && existsSync(grantPath)) {
        const g = JSON.parse(readFileSync(grantPath, "utf8")) as VerifiedGrant;
        digest = g.digest;
      }
      if (!DIGEST_HEX.test(digest)) digest = "0".repeat(64);
      const prevDigest = folded.entries.length === 0 ? "0".repeat(64) : folded.entries[folded.entries.length - 1].entryDigest;
      const baseEntry = {
        schema: 1 as const,
        seq: folded.entries.length + 1,
        utc: new Date().toISOString(),
        grantId,
        digest,
        prevDigest,
        actor: "michael",
      };
      const entry: RevocationEntry = { ...baseEntry, entryDigest: revocationEntryDigest(baseEntry) };
      const fd = openSync(revPath, constants.O_APPEND | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
      try {
        writeFileSync(fd, JSON.stringify(entry) + "\n");
        fsyncSync(fd);
      } finally {
        closeSync(fd);
      }
      return {
        code: 0,
        lines: [JSON.stringify({ ok: true, grantId, state: "revoked", alreadyRevoked: false, seq: entry.seq, utc: entry.utc, entryDigest: entry.entryDigest })],
        verdict: "revoked",
        contractSha: digest,
        unmet: [],
        meta: { grant_id: grantId, seq: entry.seq },
      };
    } finally {
      outer.releaseOnce();
    }
  }

  if (sub === "show") {
    const args = rest.slice(1);
    let grantId: string;
    if (args.length === 1 && !args[0].startsWith("--")) {
      grantId = args[0];
    } else {
      const sf = flags(args);
      checkAllowedFlags(sf, ["--id"]);
      grantId = need(sf, "id");
    }
    if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(grantId)) throw new BadInput("field=id reason=bad-grant-id");
    if (typeof ctx.grantVerifier !== "function") throw new StoreFailure("grant-verifier-load");
    const outer = acquireFdLockSync(grantsLockFile(ctx), false);
    try {
      const grantPath = join(gDir, "grants", `${grantId}.json`);
      if (!existsSync(grantPath)) return { code: 1, lines: [`REFUSED grant-missing id=${grantId}`], verdict: "refused", contractSha: "", unmet: [] };
      const verified = ctx.grantVerifier(gDir, grantId, ctx.home);
      if (!verified.ok) return { code: 1, lines: [`REFUSED ${verified.reason}`], verdict: "refused", contractSha: "", unmet: [] };
      let revText: string | null = null;
      try { revText = readFileSync(join(gDir, "revocations.jsonl"), "utf8"); } catch { revText = null; }
      const rev = foldRevocations(revText);
      if (!rev.ok) throw new StoreFailure(rev.reason);
      let holdsText: string | null = null;
      try { holdsText = readFileSync(join(gDir, "holds.jsonl"), "utf8"); } catch { holdsText = null; }
      const holds = foldHolds(holdsText);
      if (!holds.ok) throw new StoreFailure(holds.reason);
      const revEntry = rev.byGrantId.get(grantId) ?? null;
      return {
        code: 0,
        lines: [JSON.stringify({ grant: verified.grant, revoked: revEntry !== null, revocation: revEntry })],
        verdict: "shown",
        contractSha: verified.grant.digest,
        unmet: [],
      };
    } finally {
      outer.releaseOnce();
    }
  }

  const f = flags(rest.slice(1));
  if (sub === "hold") {
    checkAllowedFlags(f, ["--kind", "--instance", "--run", "--decision", "--repo", "--target", "--owner-ref"]);
    const kind = need(f, "kind");
    if (kind !== "hold" && kind !== "stop") throw new BadInput("field=kind reason=must-be-hold-or-stop");
    const entry: HoldEntry = {
      schema: 1,
      utc: new Date().toISOString(),
      decisionInstance: need(f, "instance"),
      workflowRunId: need(f, "run"),
      decisionKind: need(f, "decision"),
      repo: need(f, "repo"),
      targetDigest: need(f, "target"),
      kind,
      ownerRef: need(f, "owner-ref"),
    };
    const outer = acquireFdLockSync(grantsLockFile(ctx), true);
    try {
      initGrantsFilesLocked(gDir);
      const holdsPath = join(gDir, "holds.jsonl");
      const currentHolds = foldHolds(readFileSync(holdsPath, "utf8"));
      if (!currentHolds.ok) throw new StoreFailure(currentHolds.reason);
      const fd = openSync(holdsPath, constants.O_APPEND | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
      try {
        writeFileSync(fd, JSON.stringify(entry) + "\n");
        fsyncSync(fd);
      } finally {
        closeSync(fd);
      }
      return { code: 0, lines: ["GRANT hold recorded"], verdict: "held", contractSha: "", unmet: [] };
    } finally {
      outer.releaseOnce();
    }
  }

  if (sub === "open") {
    checkAllowedFlags(f, ["--terms"]);
    const termsRaw = load(need(f, "terms"));
    const ct = canonicalGrantTerms(termsRaw);
    if (!ct.ok) throw new BadInput(`field=terms reason=${ct.reason}`);
    const { t3, ownerAnswersBin, store } = trustedGrantPaths(ctx);
    const key = `grant-${ct.terms.grantId}`;
    {
      const preLock = acquireFdLockSync(grantsLockFile(ctx), false);
      try {
        ensureGrantsStoreLocked(gDir, false);
        if (existsSync(join(gDir, "grants", `${ct.terms.grantId}.json`))) {
          return { code: 1, lines: ["REFUSED grant-already-finalized"], verdict: "refused", contractSha: ct.digest, unmet: [] };
        }
        if (existsSync(join(gDir, "captures", `${ct.terms.grantId}.json`))) {
          return { code: 1, lines: ["REFUSED grant-capture-already-exists"], verdict: "refused", contractSha: ct.digest, unmet: [] };
        }
      } finally {
        preLock.releaseOnce();
      }
    }
    const cardText = formatGrantCardText(ct.terms, ct.digest);
    const payload = JSON.stringify({
      key,
      decision: cardText,
      recommendation: `Verify scope, exclusions, UTC expiry (${ct.terms.expiresAtUtc}), and digest ${ct.digest} before signing.`,
      choices: ["sign-grant"],
    });
    const started = spawnSync(t3, ["workflow", "start", "decision", "--key", key, "--json", "--input", payload], {
      encoding: "utf8",
      env: ctx.env,
      cwd: ctx.cwd,
      timeout: 30_000,
    });
    if (started.status !== 0) throw new StoreFailure("grant-open-t3-failed");
    let runId = "";
    try {
      const parsed = JSON.parse(started.stdout) as { run?: unknown };
      const runObj = parsed && typeof parsed === "object" && !Array.isArray(parsed)
        ? (parsed as Record<string, unknown>).run
        : null;
      if (!runObj || typeof runObj !== "object" || Array.isArray(runObj)) {
        throw new StoreFailure("grant-open-no-run-id");
      }
      const r = runObj as Record<string, unknown>;
      const rawRunId = typeof r.runId === "string" ? r.runId : typeof r.id === "string" ? r.id : "";
      if (!rawRunId || !/^[A-Za-z0-9._-]+$/.test(rawRunId)) {
        throw new StoreFailure("grant-open-no-run-id");
      }
      if (r.workflow !== "decision") {
        throw new StoreFailure("grant-open-wrong-workflow");
      }
      const status = typeof r.status === "string" ? r.status : "";
      if (status !== "running" && status !== "waiting" && status !== "pending") {
        throw new StoreFailure(`grant-open-non-open-status:${status || "missing"}`);
      }
      if (r.endedAt !== undefined && r.endedAt !== null) {
        throw new StoreFailure("grant-open-already-ended");
      }
      if (r.idempotencyKey !== undefined && r.idempotencyKey !== null && r.idempotencyKey !== key) {
        throw new StoreFailure("grant-open-idempotency-key-mismatch");
      }
      runId = rawRunId;
    } catch (err) {
      if (err instanceof StoreFailure) throw err;
      throw new StoreFailure("grant-open-bad-t3-json");
    }
    const ref = `t3:${runId}:decision`;
    // Bounded wait for workflow_waits row without holding obl-grants/lock.
    const sleepBuf = new Int32Array(new SharedArrayBuffer(4));
    const waitDeadline = Date.now() + 5_000;
    while (true) {
      const chk = spawnSync(
        ownerAnswersBin,
        ["--check-grant-open", "--ref", ref, "--key", key, "--store", store],
        { encoding: "utf8", env: ctx.env, cwd: ctx.cwd, timeout: 10_000 },
      );
      if (chk.status === 0) break;
      if (chk.status !== 2) throw new StoreFailure("grant-open-store-rejected");
      if (Date.now() >= waitDeadline) throw new StoreFailure("grant-open-wait-timeout");
      Atomics.wait(sleepBuf, 0, 0, 50);
    }
    const outer = acquireFdLockSync(grantsLockFile(ctx), true);
    try {
      initGrantsFilesLocked(gDir);
      const capPath = join(gDir, "captures", `${ct.terms.grantId}.json`);
      if (existsSync(capPath)) throw new StoreFailure("grant-capture-already-exists");
      const cap = spawnSync(ownerAnswersBin, ["--capture-grant", "--ref", ref, "--key", key, "--store", store, "--out", capPath], {
        encoding: "utf8",
        env: ctx.env,
        cwd: ctx.cwd,
        timeout: 30_000,
      });
      if (cap.status !== 0) throw new StoreFailure("grant-capture-failed");
      return {
        code: 0,
        lines: [JSON.stringify({ ok: true, grantId: ct.terms.grantId, digest: ct.digest, ref, runId, capturePath: capPath })],
        verdict: "opened",
        contractSha: ct.digest,
        unmet: [],
        meta: { grant_id: ct.terms.grantId, ref },
      };
    } finally {
      outer.releaseOnce();
    }
  }

  if (sub === "capture") {
    checkAllowedFlags(f, ["--id", "--ref"]);
    const grantId = need(f, "id");
    if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(grantId)) throw new BadInput("field=id reason=bad-grant-id");
    const ref = need(f, "ref");
    if (!/^t3:[A-Za-z0-9._-]+:decision$/.test(ref)) throw new BadInput("field=ref reason=bad-grant-ref");
    const { ownerAnswersBin, store } = trustedGrantPaths(ctx);
    const key = `grant-${grantId}`;
    const outer = acquireFdLockSync(grantsLockFile(ctx), true);
    try {
      initGrantsFilesLocked(gDir);
      const capPath = join(gDir, "captures", `${grantId}.json`);
      if (existsSync(capPath)) throw new StoreFailure("grant-capture-already-exists");
      const cap = spawnSync(ownerAnswersBin, ["--capture-grant", "--ref", ref, "--key", key, "--store", store, "--out", capPath], {
        encoding: "utf8",
        env: ctx.env,
        cwd: ctx.cwd,
        timeout: 30_000,
      });
      if (cap.status !== 0) throw new StoreFailure("grant-capture-failed");
      return { code: 0, lines: [JSON.stringify({ ok: true, grantId, ref, capturePath: capPath })], verdict: "captured", contractSha: "", unmet: [] };
    } finally {
      outer.releaseOnce();
    }
  }

  if (sub === "finalize") {
    checkAllowedFlags(f, ["--id", "--ref", "--terms"]);
    const grantId = need(f, "id");
    if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(grantId)) throw new BadInput("field=id reason=bad-grant-id");
    const ref = need(f, "ref");
    if (!/^t3:[A-Za-z0-9._-]+:decision$/.test(ref)) throw new BadInput("field=ref reason=bad-grant-ref");
    const termsRaw = load(need(f, "terms"));
    const ctTerms = canonicalGrantTerms(termsRaw);
    if (!ctTerms.ok) throw new BadInput(`field=terms reason=${ctTerms.reason}`);
    if (ctTerms.terms.grantId !== grantId) {
      return { code: 1, lines: ["REFUSED grant-id-terms-mismatch"], verdict: "refused", contractSha: ctTerms.digest, unmet: [] };
    }
    const { ownerAnswersBin, store } = trustedGrantPaths(ctx);
    const key = `grant-${grantId}`;
    const outer = acquireFdLockSync(grantsLockFile(ctx), true);
    try {
      initGrantsFilesLocked(gDir);
      const grantPath = join(gDir, "grants", `${grantId}.json`);
      if (existsSync(grantPath)) {
        return { code: 1, lines: ["REFUSED grant-already-finalized"], verdict: "refused", contractSha: ctTerms.digest, unmet: [] };
      }
      const capPath = join(gDir, "captures", `${grantId}.json`);
      if (!existsSync(capPath)) return { code: 1, lines: ["REFUSED missing-capture"], verdict: "refused", contractSha: "", unmet: [] };
      const tmpEv = join(gDir, `finalize-${grantId}-${process.pid}.tmp.json`);
      const fin = spawnSync(
        ownerAnswersBin,
        ["--grant-finalize", "--ref", ref, "--capture", capPath, "--store", store, "--key", key, "--out", tmpEv],
        {
          encoding: "utf8",
          env: ctx.env,
          cwd: ctx.cwd,
          timeout: 30_000,
        },
      );
      if (fin.status !== 0) {
        try { unlinkSync(tmpEv); } catch { /* ignore */ }
        return { code: 1, lines: ["REFUSED grant-finalize-store-failed"], verdict: "refused", contractSha: "", unmet: [] };
      }
      let evDoc: unknown;
      try {
        evDoc = JSON.parse(readFileSync(tmpEv, "utf8"));
      } finally {
        try { unlinkSync(tmpEv); } catch { /* ignore */ }
      }
      const consumed = readConsumedMessageIds(gDir);
      const verified = verifyGrantCreation(termsRaw, evDoc, consumed);
      if (!verified.ok) {
        return { code: 1, lines: [`REFUSED ${verified.reason}`], verdict: "refused", contractSha: "", unmet: [] };
      }
      if (hasDuplicateGrantIdentity(gDir, grantId, verified.grant.ref, verified.grant.runId, verified.grant.waitId)) {
        return { code: 1, lines: ["REFUSED duplicate-grant-provenance-identity"], verdict: "refused", contractSha: verified.grant.digest, unmet: [] };
      }
      const revCheck = foldRevocations(readFileSync(join(gDir, "revocations.jsonl"), "utf8"));
      if (!revCheck.ok) throw new StoreFailure(revCheck.reason);
      if (revCheck.byGrantId.has(grantId)) {
        return { code: 1, lines: ["REFUSED grant-already-revoked"], verdict: "refused", contractSha: verified.grant.digest, unmet: [] };
      }
      const holdsCheck = foldHolds(readFileSync(join(gDir, "holds.jsonl"), "utf8"));
      if (!holdsCheck.ok) throw new StoreFailure(holdsCheck.reason);
      const tmpGrant = writeTempSynced(grantPath, JSON.stringify(verified.grant, null, 2) + "\n", "grant-write-failed");
      try {
        // Crash-safe ordering: durably consume message ID BEFORE publishing grant file.
        if (verified.grant.consumedMessageId) {
          const msgPath = join(gDir, "consumed-messages.jsonl");
          const fd = openSync(msgPath, constants.O_APPEND | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
          try {
            writeFileSync(
              fd,
              JSON.stringify({ messageId: verified.grant.consumedMessageId, grantId, ref: verified.grant.ref, utc: new Date().toISOString() }) + "\n",
            );
            fsyncSync(fd);
          } finally {
            closeSync(fd);
          }
        }
        commitExclusiveFile(tmpGrant, grantPath, "grant-write-failed");
      } finally {
        if (existsSync(tmpGrant)) {
          try { unlinkSync(tmpGrant); } catch { /* ignore */ }
        }
      }
      return {
        code: 0,
        lines: [JSON.stringify({ ok: true, grantId, digest: verified.grant.digest, signingMethod: verified.grant.signingMethod })],
        verdict: "finalized",
        contractSha: verified.grant.digest,
        unmet: [],
        meta: { grant_id: grantId, signing_method: verified.grant.signingMethod },
      };
    } finally {
      outer.releaseOnce();
    }
  }

  throw new BadInput("unknown-grant-cmd");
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
  if (cmd === "grant") return doGrant(ctx, rest);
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
      if (isInsideDir(path, chainsDir(ctx))) return false;
      if (isInsideDir(path, grantsDir(ctx))) return false;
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
  if (cmd === "grant") {
    try {
      const mod = await import("./owner-answers.ts");
      ctx.grantVerifier = mod.verifyGrantOnDiskWithStore;
    } catch {
      ctx.grantVerifier = "import-failed";
    }
    return;
  }
  let rest: string[];
  if (cmd === "evaluate" || cmd === "amend" || cmd === "chain" || cmd === "waive") {
    rest = ctx.argv.slice(1);
  } else if (cmd === "ruling" && ctx.argv[1] === "add") {
    rest = ctx.argv.slice(2);
  } else {
    return;
  }
  let f: Flags;
  try {
    f = flags(rest);
  } catch {
    return; // bad args: execute reports them
  }
  if (cmd === "ruling" && f["--chain"] === undefined) return;
  const needsOwner = f["--owner-answers"] !== undefined;
  const needsStanding = cmd === "evaluate" && f["--standing-proof"] !== undefined;
  if (!needsOwner && !needsStanding) return;
  try {
    const mod = await import("./owner-answers.ts");
    if (needsOwner) ctx.ownerAdapter = mod.loadOwnerAnswers;
    if (needsStanding) ctx.grantVerifier = mod.verifyGrantOnDiskWithStore;
  } catch {
    if (needsOwner) ctx.ownerAdapter = "import-failed";
    if (needsStanding) ctx.grantVerifier = "import-failed";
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
