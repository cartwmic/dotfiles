// Turns one change record into the four inputs `obl evaluate` takes: contract.json, evidence.json,
// target.json and owner-answers.json. Rows come from a fixed template; the record supplies evidence only.
// Full records (reviewSource.kind "full") name their plan card: the highest-round approve-plan* on workflowId.
// Adopt records (kind "adopt") name the approve-adopt-intent card: owner-gate records name it on their own
// workflowId; inherited-record records walk reviewSource.inheritedRecord to the ancestor that names it. Any fault
// on that walk leaves the owner row with no evidence (owner-ref-unresolved); no card is ever guessed.
//
// Usage: node --experimental-strip-types record.ts --record <file> --pr-head <sha> --out <dir> [--repo <dir>]
// Exit 0: inputs written. 1: BLOCKED <cause> (refused whole). 2: BAD-INPUT <cause>. 3: FAILED <cause> (execution failure).
// On any non-zero exit nothing is written to --out.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { loadBars, repoSlug, resolveBarWithPaths } from "../seats/load-bars.ts";
import { defaultSuiteSpec, evaluateSuitePolicy, suitePolicyForRepo } from "../workflow_clients/suite-proof.ts";
import type { SuitePolicyDecision, SuitePolicyEntry, SuiteSpec } from "../workflow_clients/suite-proof.ts";
import { addRuling, contractDigest } from "./kernel.ts";
import type { Contract } from "./kernel.ts";
import { parseStore } from "./validate.ts";

const PASSING = ["pass", "hit", "hit-after-wait"];
const AUTHOR = "change-builder";
const MODES = ["report", "enforce"];
const FLAGS = ["--record", "--pr-head", "--out", "--repo", "--chain-digest", "--chain"];
const REQUIRED = ["--record", "--pr-head", "--out"];
const SHA40 = /^[0-9a-f]{40}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const WORKFLOW_ID = /^[A-Za-z0-9_-]{1,128}$/;
const SOURCE = "record.ts";
const PLAN_ROUNDS = 9;
const ADOPT_CARD = "approve-adopt-intent";
const HOP_CAP = 10;
const FLOCK = "/usr/bin/flock";
const RULING_LEDGER_KEYS = ["schema", "utc", "run_id", "root_digest", "source", "intent_sha", "index", "prev_digest", "digest", "type", "actor", "id"];
const WAIVE_LEDGER_KEYS = ["schema", "utc", "run_id", "root_digest", "source", "intent_sha", "index", "prev_digest", "digest", "type", "actor", "row", "head", "owner_ref", "card_ref"];

const SQLITE_WAIVER_PRECHECK_PY = [
  "import json, pathlib, sqlite3, sys",
  "store, mids = sys.argv[1], sys.argv[2:]",
  "uri = pathlib.Path(store).expanduser().resolve().as_uri() + '?mode=ro'",
  "try:",
  "    conn = sqlite3.connect(uri, uri=True)",
  "except sqlite3.Error:",
  "    sys.exit(3)",
  "try:",
  "    rows = list(conn.execute(\"SELECT run_id, name, result_json FROM workflow_steps WHERE kind = 'ask'\"))",
  "    out = {}",
  "    for mid in mids:",
  "        refs = []",
  "        for run_id, name, raw in rows:",
  "            if raw is None:",
  "                continue",
  "            try:",
  "                res = json.loads(raw)",
  "            except (TypeError, ValueError):",
  "                continue",
  "            if isinstance(res, dict) and res.get('ownerMessage') == mid:",
  "                refs.append(f't3:{run_id}:{name}')",
  "        msg = conn.execute('SELECT 1 FROM orchestration_v2_projection_messages WHERE message_id = ?', (mid,)).fetchone()",
  "        out[mid] = {'refs': refs, 'has_message': msg is not None}",
  "    print(json.dumps(out))",
  "except sqlite3.Error:",
  "    sys.exit(3)",
  "finally:",
  "    conn.close()",
].join("\n");

type Obj = Record<string, any>;
type Files = Record<string, string>;
type CardRule = "plan" | "adopt";
type Namer = { workflowId: string; rule: CardRule };
type WaiverLedgerRef = { row: string; head: string; owner_ref: string; card_ref: string };
type LedgerEntry = Obj & { type: "ruling" | "waive"; prev_digest: string; digest: string; actor: string };
type SuitePolicyTrace = {
  result: "required" | "omitted" | "refused";
  suite: string | null;
  command: string | null;
  reason: string;
};
type Trace = {
  record: string | null;
  prHead: string | null;
  repo: string | null;
  base: string | null;
  tree: string | null;
  bar: string | null;
  mode: string | null;
  suitePolicy: SuitePolicyTrace | null;
  rows: Map<string, string>;
  rowIds: string[];
  notes: string[];
  outDir: string | null;
  madeOut: boolean;
  stage: string | null;
  ownerRef: Obj | null;
  operation: string;
  chainDigest: string | null;
  chainSource: string | null;
  waiverRefs: string[];
  exportedAnswerCount: number;
  unrelatedAnswerCount: number;
  contractSha256: string | null;
};

class Stop {
  code: number;
  cause: string;
  constructor(code: number, cause: string) {
    this.code = code;
    this.cause = cause;
  }
}

function stop(code: number, cause: string): never {
  throw new Stop(code, cause);
}

function isObj(v: unknown): v is Obj {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function sha256(text: string | Buffer): string {
  return createHash("sha256").update(text).digest("hex");
}

// Row cause: the first one the adapter sets for a row wins. The kernel's own verdict is in obl.jsonl.
function noteRow(t: Trace, row: string, cause: string): void {
  if (!t.rows.has(row)) t.rows.set(row, cause);
}

function stateHome(): string {
  return process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state");
}

function git(repo: string, args: string[]): string {
  return execFileSync("git", ["-C", repo, ...args], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] });
}

function kindOf(p: string): "file" | "dir" | null {
  const st = fs.statSync(p, { throwIfNoEntry: false });
  if (!st) return null;
  return st.isDirectory() ? "dir" : st.isFile() ? "file" : null;
}

// The mode file holds exactly `report` or `enforce`, with one trailing newline allowed. Anything else blocks.
function readMode(): string {
  const file = path.join(os.homedir(), ".config", "agent-harness", "obligations-mode");
  let text: string;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch {
    return stop(1, "obligations-mode-invalid");
  }
  const word = text.endsWith("\n") ? text.slice(0, -1) : text;
  if (!MODES.includes(word)) return stop(1, "obligations-mode-invalid");
  return word;
}

function parseArgs(argv: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (let i = 0; i < argv.length; i += 2) {
    const key = argv[i] ?? "";
    const value = argv[i + 1];
    if (!FLAGS.includes(key) || value === undefined || Object.hasOwn(out, key)) stop(2, "bad-args");
    out[key] = value;
  }
  for (const k of REQUIRED) if (!Object.hasOwn(out, k)) stop(2, "bad-args");
  return out;
}

function readRecord(file: string): Obj {
  let raw: unknown;
  try {
    raw = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return stop(2, "bad-record");
  }
  if (!isObj(raw)) return stop(2, "bad-record");
  return raw;
}

function readStateFile(file: string): Buffer | null {
  try {
    return fs.readFileSync(file);
  } catch {
    return null;
  }
}

// The suite evidence: only what suite-proof.ts already writes (its pair and the receipts it names). Nothing is invented.
function suiteEvidence(t: Trace, record: Obj, prHead: string, tree: string, spec: SuiteSpec): Obj | null {
  const sp = record.suiteProof;
  if (sp === undefined || sp === null) {
    noteRow(t, "suite", "no-suite-proof");
    return null;
  }
  if (!isObj(sp)) {
    noteRow(t, "suite", "suite-receipt-invalid");
    return null;
  }
  if (!PASSING.includes(sp.outcome)) {
    // A failed run writes no pair and no receipt, so the failure is recorded here and nothing is read.
    noteRow(t, "suite", "suite-failed");
    return suiteItem(prHead, tree, record.baseSha, 1, 0, spec);
  }
  if (typeof sp.key !== "string" || !DIGEST.test(sp.key)) stop(2, "bad-suite-key");
  const agentOps = path.join(stateHome(), "agent-ops");
  const raw = readStateFile(path.join(agentOps, "suite-pairs", sp.key + ".json"));
  if (raw === null || sha256(raw) !== sp.key) {
    noteRow(t, "suite", "suite-pair-missing");
    return null;
  }
  let pair: unknown;
  try {
    pair = JSON.parse(raw.toString("utf8"));
  } catch {
    pair = null;
  }
  if (
    !isObj(pair) || pair.suite !== spec.suite || !Array.isArray(pair.legs) || pair.legs.length !== 2 ||
    typeof pair.head !== "string" || typeof pair.base !== "string" || typeof pair.tree !== "string" ||
    !pair.legs.every((leg: unknown) => isObj(leg) && typeof leg.key === "string" && DIGEST.test(leg.key))
  ) {
    noteRow(t, "suite", "suite-receipt-invalid");
    return null;
  }
  let skipped = 0;
  let allZero = true;
  for (const leg of pair.legs as Obj[]) {
    const r = readStateFile(path.join(agentOps, "suite-receipts", leg.key + ".json"));
    let top: unknown = null;
    try {
      top = r === null ? null : JSON.parse(r.toString("utf8"));
    } catch {
      top = null;
    }
    const o = isObj(top) && isObj(top.obl) ? top.obl : null;
    const inputs = o && isObj(o.inputs) ? o.inputs : null;
    const rec = o && isObj(o.receipt) ? o.receipt : null;
    const shaped = isObj(top) && top.ok === true && top.key === leg.key && top.suite === spec.suite && top.tree === pair.tree &&
      inputs !== null && inputs.head === pair.head && inputs.tree === pair.tree &&
      rec !== null && Number.isInteger(rec.exit) && Number.isInteger(rec.skips) && rec.skips >= 0;
    if (!shaped || rec === null || inputs === null) {
      noteRow(t, "suite", "suite-receipt-invalid");
      return null;
    }
    if (inputs.parser !== spec.parser || rec.skip_parser !== spec.parser) {
      noteRow(t, "suite", "suite-parser-mismatch");
      return null;
    }
    skipped += rec.skips;
    if (rec.exit !== 0) allZero = false;
  }
  // Same order as the kernel's checks: errored, then stale, then moved-base, then skipped.
  if (!allZero) noteRow(t, "suite", "suite-failed");
  if (pair.head !== prHead || pair.tree !== tree) noteRow(t, "suite", "suite-stale");
  if (pair.base !== record.baseSha) noteRow(t, "suite", "suite-base-moved");
  if (skipped > 0) noteRow(t, "suite", "suite-skipped");
  return suiteItem(pair.head, pair.tree, pair.base, allZero ? 0 : 1, skipped, spec);
}

function suiteItem(head: string, tree: string, base: string, exit: number, skipped: number, spec: SuiteSpec): Obj {
  return { row: "suite", kind: "static", producer: "suite-proof", command: spec.command, head, tree, base, status: "ok", exit, skipped };
}

// Owner evidence: the owner-answers command copies only the requested T3 card refs; this helper verifies
// exported bindings against the requested refs and selects the approval card when ownerNamer is present.
function approvalRefsFor(namer: Namer): string[] {
  const names = namer.rule === "adopt"
    ? [ADOPT_CARD]
    : ["approve-plan", ...Array.from({ length: PLAN_ROUNDS }, (_, i) => "approve-plan-o" + (i + 1))];
  return names.map((name) => "t3:" + namer.workflowId + ":" + name);
}

function selectApprovalItem(t: Trace, answers: Obj[], workflowId: string, rule: CardRule): Obj | null {
  if (rule === "adopt") {
    const want = "t3:" + workflowId + ":" + ADOPT_CARD;
    if (!answers.some((a) => isObj(a) && a.ref === want && a.answeredAt)) {
      noteRow(t, "owner-intent", "no-adopt-card");
      return null;
    }
    return { row: "owner-intent", kind: "owner", producer: "owner-answers", owner_ref: want };
  }
  const capRef = "t3:" + workflowId + ":approve-plan-o" + PLAN_ROUNDS;
  if (answers.some((a) => isObj(a) && a.ref === capRef && a.answeredAt)) stop(1, "plan-rounds-over-cap");
  const re = new RegExp("^t3:" + workflowId + ":approve-plan(?:-o([1-9][0-9]*))?$");
  let best: { round: number; ref: string } | null = null;
  for (const a of answers) {
    if (!isObj(a) || typeof a.ref !== "string" || !a.answeredAt) continue;
    const m = re.exec(a.ref);
    if (!m) continue;
    const round = m[1] === undefined ? 0 : Number(m[1]);
    if (best === null || round > best.round) best = { round, ref: a.ref };
  }
  if (best === null) {
    noteRow(t, "owner-intent", "no-plan-card");
    return null;
  }
  return { row: "owner-intent", kind: "owner", producer: "owner-answers", owner_ref: best.ref };
}

function exportOwnerAnswers(
  t: Trace,
  ownerNamer: Namer | null,
  waivers: WaiverLedgerRef[],
  stage: string,
): { item: Obj | null; raw: string | null } {
  const approvalRefs = ownerNamer === null ? [] : approvalRefsFor(ownerNamer);
  const waiverRefs = [...new Set(waivers.map((w) => w.card_ref))];
  const refs = [...new Set([...approvalRefs, ...waiverRefs])];
  if (refs.length === 0) return { item: null, raw: null };

  const store = process.env.OBL_T3_STORE || path.join(os.homedir(), ".t3", "userdata", "statev2.sqlite");
  if (kindOf(store) !== "file") stop(3, "t3-store-missing");
  const outFile = path.join(stage, "owner-answers.json");
  try {
    execFileSync("owner-answers", ["--store", store, "--out", outFile, ...refs.flatMap((r) => ["--ref", r])], {
      stdio: ["ignore", "ignore", "ignore"],
    });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "ENOENT") stop(3, "owner-answers-missing");
    stop(3, "owner-answers-error");
  }
  // A zero exit that wrote no file is an exporter error, not a crash (approved plan: owner-answers-error).
  let raw: string;
  try {
    raw = fs.readFileSync(outFile, "utf8");
  } catch {
    return stop(3, "owner-answers-error");
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return stop(3, "owner-answers-error");
  }
  if (!isObj(parsed) || parsed.schema !== 1 || !Array.isArray(parsed.answers)) stop(3, "owner-answers-error");
  const answers = parsed.answers as Obj[];
  for (const a of answers) {
    if (!isObj(a) || typeof a.ref !== "string" || !refs.includes(a.ref)) {
      t.unrelatedAnswerCount += 1;
      stop(1, "unrelated-owner-answer");
    }
  }
  for (const w of waivers) {
    const byRefAndMsg = answers.filter((a) => a.ref === w.card_ref && isObj(a.ownerMessage) && a.ownerMessage.id === w.owner_ref);
    const byMsg = answers.filter((a) => isObj(a.ownerMessage) && a.ownerMessage.id === w.owner_ref);
    if (byRefAndMsg.length !== 1 || byMsg.length !== 1) stop(1, "waiver-export-mismatch");
  }
  t.exportedAnswerCount = answers.length;
  const item = ownerNamer === null ? null : selectApprovalItem(t, answers, ownerNamer.workflowId, ownerNamer.rule);
  return { item, raw };
}

function isExactToken(v: unknown): v is string {
  return typeof v === "string" && v !== "" && v.trim() === v && !/\s/.test(v);
}

function hasExactKeys(obj: Obj, allowed: string[]): boolean {
  const keys = Object.keys(obj);
  return keys.length === allowed.length && allowed.every((k) => Object.hasOwn(obj, k));
}

function resolvePersonalSource(record: Obj, recordPath: string): string | null {
  const root = fs.realpathSync(path.dirname(recordPath));
  const self = fs.realpathSync(recordPath);
  const within = (p: string): boolean => p.startsWith(root + path.sep);
  const seen = new Set<string>([self]);
  let node: Obj = record;
  for (let hop = 0; ; hop++) {
    if (typeof node.workflowId !== "string" || !WORKFLOW_ID.test(node.workflowId)) return null;
    const rs: Obj | null = isObj(node.reviewSource) ? node.reviewSource : null;
    if (rs === null) return hop === 0 ? node.workflowId : null;
    if (rs.kind === "full") return node.workflowId;
    if (rs.kind !== "adopt") return null;
    const link = rs.inheritedRecord;
    const hasLink = link !== undefined && link !== null;
    if (!hasLink) {
      return rs.intentApprovedBy === "inherited-record" ? null : node.workflowId;
    }
    if (typeof link !== "string" || link === "") return null;

    const next = hop + 1;
    if (next > HOP_CAP) return null;
    const lexical = path.resolve(root, link);
    let real: string;
    try {
      real = fs.realpathSync(lexical);
    } catch {
      return null;
    }
    if (!within(real) || seen.has(real)) return null;
    let raw: unknown = null;
    try {
      if (fs.statSync(real).isFile()) raw = JSON.parse(fs.readFileSync(real, "utf8"));
    } catch {
      raw = null;
    }
    if (!isObj(raw)) return null;
    seen.add(real);
    node = raw;
  }
}

function readChainLedger(
  liveSource: string,
  chainDigest: string,
  liveIntentSha: string | null,
  shared: boolean,
): LedgerEntry[] {
  const ledgerKey = sha256(JSON.stringify([liveSource, chainDigest]));
  const ledgerFile = path.join(stateHome(), "agent-harness", "obl-chains", ledgerKey + ".jsonl");
  let fd: number;
  try {
    fd = fs.openSync(ledgerFile, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "ENOENT") return [];
    stop(3, "chain-ledger-corrupt");
  }
  try {
    if (!fs.fstatSync(fd).isFile()) stop(3, "chain-ledger-corrupt");
    try {
      if (process.platform === "linux" && fs.existsSync(FLOCK)) {
        execFileSync(FLOCK, ["-s", "-w", "5", "3"], { stdio: ["ignore", "ignore", "ignore", fd], timeout: 5000 });
      } else {
        execFileSync("python3", ["-I", "-c", "import fcntl; fcntl.flock(3, fcntl.LOCK_SH)"], {
          stdio: ["ignore", "ignore", "ignore", fd], timeout: 5000,
        });
      }
    } catch {
      stop(3, "chain-ledger-corrupt");
    }
    let text: string;
    try {
      text = new TextDecoder("utf-8", { fatal: true }).decode(fs.readFileSync(fd));
    } catch {
      stop(3, "chain-ledger-corrupt");
    }
    const parsed = parseStore(text);
    if (!parsed.ok) stop(3, "chain-ledger-corrupt");
    const entries: LedgerEntry[] = [];
    for (let i = 0; i < parsed.records.length; i += 1) {
      const raw = parsed.records[i];
      if (!isObj(raw)) stop(3, "chain-ledger-corrupt");
      if (raw.schema !== 1 || typeof raw.utc !== "string" || raw.utc === "") stop(3, "chain-ledger-corrupt");
      if (raw.run_id !== null && typeof raw.run_id !== "string") stop(3, "chain-ledger-corrupt");
      if (typeof raw.root_digest !== "string" || typeof raw.source !== "string") stop(3, "chain-ledger-corrupt");
      if (raw.intent_sha !== null && typeof raw.intent_sha !== "string") stop(3, "chain-ledger-corrupt");
      if (!Number.isInteger(raw.index) || raw.index !== i) stop(3, "chain-ledger-corrupt");
      if (typeof raw.prev_digest !== "string" || !DIGEST.test(raw.prev_digest)) stop(3, "chain-ledger-corrupt");
      if (typeof raw.digest !== "string" || !DIGEST.test(raw.digest)) stop(3, "chain-ledger-corrupt");
      if (raw.type === "ruling") {
        if (!hasExactKeys(raw, RULING_LEDGER_KEYS) || typeof raw.actor !== "string" || typeof raw.id !== "string") {
          stop(3, "chain-ledger-corrupt");
        }
      } else if (raw.type === "waive") {
        if (
          !hasExactKeys(raw, WAIVE_LEDGER_KEYS) ||
          raw.actor !== "michael" ||
          !isExactToken(raw.row) ||
          !isExactToken(raw.head) ||
          !isExactToken(raw.owner_ref) ||
          !isExactToken(raw.card_ref)
        ) {
          stop(3, "chain-ledger-corrupt");
        }
      } else {
        stop(3, "chain-ledger-corrupt");
      }
      if (raw.source !== liveSource || raw.root_digest !== chainDigest) stop(1, "chain-source-mismatch");
      if ((shared || raw.intent_sha !== null) && raw.intent_sha !== liveIntentSha) stop(1, "chain-source-mismatch");
      const expectedPrev = i === 0 ? chainDigest : entries[i - 1].digest;
      if (raw.prev_digest !== expectedPrev) stop(3, "chain-ledger-corrupt");
      entries.push(raw as LedgerEntry);
    }
    return entries;
  } finally {
    fs.closeSync(fd);
  }
}

function verifyChainFileAgainstLedger(chainFile: string, ledger: LedgerEntry[]): void {
  let raw: unknown;
  try {
    raw = JSON.parse(fs.readFileSync(chainFile, "utf8"));
  } catch {
    stop(2, "bad-chain");
  }
  if (!Array.isArray(raw)) stop(2, "bad-chain");
  for (const r of raw) {
    if (!isObj(r) || !isObj(r.delta)) stop(2, "bad-chain");
    for (const k of ["prev_digest", "digest", "type", "source"]) {
      if (typeof r[k] !== "string") stop(2, "bad-chain");
    }
  }
  if (raw.length !== ledger.length) stop(1, "chain-mismatch");
  for (let i = 0; i < raw.length; i += 1) {
    const rec = raw[i] as Obj;
    const entry = ledger[i];
    if (rec.prev_digest !== entry.prev_digest || rec.digest !== entry.digest || rec.type !== entry.type || rec.source !== entry.actor) {
      stop(1, "chain-mismatch");
    }
    if (rec.delta.op !== rec.type || rec.delta.author !== rec.source) stop(1, "chain-mismatch");
    if (entry.type === "ruling") {
      if (!isObj(rec.delta.ruling) || rec.delta.ruling.id !== entry.id || rec.delta.ruling.by !== entry.actor) {
        stop(1, "chain-mismatch");
      }
    } else {
      const w = rec.delta.waiver;
      if (!isObj(w) || w.row !== entry.row || w.head !== entry.head || w.owner_ref !== entry.owner_ref || w.author !== "michael") {
        stop(1, "chain-mismatch");
      }
    }
  }
}

function precheckWaiversInStore(waivers: WaiverLedgerRef[]): void {
  if (waivers.length === 0) return;
  const store = process.env.OBL_T3_STORE || path.join(os.homedir(), ".t3", "userdata", "statev2.sqlite");
  if (kindOf(store) !== "file") stop(3, "t3-store-missing");
  const msgIds = [...new Set(waivers.map((w) => w.owner_ref))];
  let out = "";
  try {
    out = execFileSync("python3", ["-I", "-c", SQLITE_WAIVER_PRECHECK_PY, store, ...msgIds], {
      encoding: "utf8", stdio: ["ignore", "pipe", "ignore"],
    });
  } catch {
    stop(3, "t3-store-unreadable");
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(out);
  } catch {
    stop(3, "t3-store-unreadable");
  }
  if (!isObj(parsed)) stop(3, "t3-store-unreadable");
  for (const w of waivers) {
    const res = parsed[w.owner_ref];
    if (!isObj(res) || !Array.isArray(res.refs)) stop(3, "t3-store-unreadable");
    if (res.refs.length === 0) stop(1, "waiver-ref-absent");
    if (res.refs.length > 1) stop(1, "waiver-ref-duplicate");
    const storeRef = res.refs[0];
    if (typeof storeRef !== "string" || storeRef !== w.card_ref) stop(1, "waiver-ref-mismatch");
    if (res.has_message !== true) stop(1, "waiver-message-absent");
  }
}

// The digest and workflowId every record on the walk must carry (the child included). An empty digest never matches.
function adoptFault(rec: Obj): string | null {
  if (rec.approvedIntentSha === undefined || rec.approvedIntentSha === null) return "missing-intent-sha";
  if (rec.approvedIntentSha === "") return "digest-empty";
  if (typeof rec.approvedIntentSha !== "string" || !DIGEST.test(rec.approvedIntentSha)) return "digest-invalid";
  if (rec.workflowId === undefined || rec.workflowId === null) return "missing-workflow-id";
  if (typeof rec.workflowId !== "string" || !WORKFLOW_ID.test(rec.workflowId)) return "bad-workflow-id";
  return null;
}

// Finds the record that names the owner's card for an adopt record. Ancestors must sit under the record's own folder.
// A fault sets t.ownerRef and returns null; the caller then leaves the owner row with no evidence. The hop in a fault
// is the record the walk was looking at (for a walk fault, the ancestor it could not read).
function resolveOwnerRef(t: Trace, record: Obj, recordPath: string): Namer | null {
  const root = fs.realpathSync(path.dirname(recordPath));
  const self = fs.realpathSync(recordPath);
  const within = (p: string): boolean => p.startsWith(root + path.sep);
  const rel = (p: string): string | null => (within(p) ? path.relative(root, p) : null);
  const fail = (hop: number, reason: string, where: string | null): null => {
    t.ownerRef = { status: "unresolved", hop, path: where, reason };
    noteRow(t, "owner-intent", "owner-ref-unresolved");
    return null;
  };
  const found = (hop: number, rule: CardRule, workflowId: string, where: string | null): Namer => {
    t.ownerRef = { status: "resolved", hop, rule, workflow_id: workflowId, path: where };
    return { workflowId, rule };
  };
  const seen = new Set<string>([self]);
  let node: Obj = record;
  let nodeReal = self;
  let childSha: string | null = null;
  for (let hop = 0; ; hop++) {
    const where = rel(nodeReal);
    const fault = adoptFault(node);
    if (fault !== null) return fail(hop, fault, where);
    if (hop === 0) childSha = node.approvedIntentSha;
    else if (node.approvedIntentSha !== childSha) return fail(hop, "digest-mismatch", where);
    const rs: Obj | null = isObj(node.reviewSource) ? node.reviewSource : null;
    if (rs === null) return fail(hop, "unresolved-kind", where);
    if (rs.kind === "full") return found(hop, "plan", node.workflowId, where);
    if (rs.kind !== "adopt") return fail(hop, "unresolved-kind", where);
    if (rs.intentApprovedBy === "owner-gate") return found(hop, "adopt", node.workflowId, where);
    if (rs.intentApprovedBy !== "inherited-record") return fail(hop, "unresolved-kind", where);

    // Inherited: step to the ancestor. Walk faults name the ancestor's hop.
    const next = hop + 1;
    if (next > HOP_CAP) return fail(next, "hop-cap", where);
    const link = rs.inheritedRecord;
    if (typeof link !== "string" || link === "") return fail(next, "bad-path", where);
    const lexical = path.resolve(root, link);
    const lexicalRel = within(lexical) ? path.relative(root, lexical) : null;
    let real: string;
    try {
      real = fs.realpathSync(lexical);
    } catch {
      return fail(next, within(lexical) ? "missing-ancestor" : "path-escape", lexicalRel);
    }
    if (!within(real)) return fail(next, "path-escape", null);
    if (seen.has(real)) return fail(next, "cycle", rel(real));
    let raw: unknown = null;
    try {
      if (fs.statSync(real).isFile()) raw = JSON.parse(fs.readFileSync(real, "utf8"));
    } catch {
      raw = null;
    }
    if (!isObj(raw)) return fail(next, "missing-ancestor", rel(real));
    seen.add(real);
    node = raw;
    nodeReal = real;
  }
}

function decide(argv: string[], t: Trace): Files {
  t.mode = readMode();
  const a = parseArgs(argv);
  if (a["--chain"] !== undefined && a["--chain-digest"] === undefined) stop(2, "bad-args");
  if (a["--chain"] !== undefined && a["--chain"].trim() === "") stop(2, "bad-args");
  if (a["--chain-digest"] !== undefined) {
    if (!DIGEST.test(a["--chain-digest"])) stop(2, "bad-chain-digest");
    t.operation = "record-chain";
    t.chainDigest = a["--chain-digest"];
  }
  t.record = path.basename(a["--record"] ?? "");
  const recordPath = path.resolve(a["--record"] ?? "");
  const prHead = a["--pr-head"] ?? "";
  t.prHead = prHead;
  if (!SHA40.test(prHead)) stop(2, "bad-pr-head");
  const outDir = path.resolve(a["--out"] ?? "");
  t.outDir = outDir;
  const outKind = kindOf(outDir);
  if (outKind === "file") stop(2, "bad-out");
  if (outKind === "dir" && fs.readdirSync(outDir).length > 0) stop(2, "bad-out");
  t.madeOut = outKind === null;

  const record = readRecord(a["--record"] ?? "");
  if (typeof record.head !== "string" || !SHA40.test(record.head) || typeof record.baseSha !== "string" || !SHA40.test(record.baseSha)) {
    stop(2, "bad-record-sha");
  }
  t.base = record.baseSha;
  const roster = record.expectedReviewers;
  if (!Array.isArray(roster) || roster.length === 0 || !roster.every((n: unknown) => typeof n === "string" && n !== "")) {
    stop(1, "no-roster");
  }
  if (new Set(roster).size !== roster.length) stop(1, "duplicate-reviewer");

  const repo = a["--repo"] ?? (typeof record.worktreePath === "string" ? record.worktreePath : "");
  if (repo === "" || kindOf(repo) !== "dir") stop(2, "no-worktree");
  let tree = "";
  try {
    tree = git(repo, ["rev-parse", "--verify", prHead + "^{tree}"]).trim();
  } catch {
    stop(2, "unknown-pr-head");
  }
  if (!SHA40.test(tree)) stop(2, "unknown-pr-head");
  t.tree = tree;

  let bars;
  try {
    bars = loadBars();
  } catch {
    stop(3, "bars-load");
  }
  let remote: string | null = null;
  try {
    remote = git(repo, ["remote", "get-url", "origin"]).trim();
  } catch {
    remote = null;
  }
  const repoId = remote ? repoSlug(remote) : "";
  t.repo = repoId || null;
  const baseResolved = remote ? resolveBarWithPaths(bars, remote, []) : null;
  if (baseResolved === null) t.notes.push("bar-unknown");
  const hasPathRules = baseResolved?.hasRules ?? false;
  let bar: "personal" | "shared" = baseResolved ? baseResolved.bar : "shared";
  // Do not log a provisional "personal" bar before path rules have been evaluated.
  if (!hasPathRules) t.bar = bar;

  if (!/^[^/\s]+\/[^/\s]+$/.test(repoId)) {
    t.suitePolicy = { result: "refused", suite: null, command: null, reason: "repo-unknown" };
    stop(1, "repo-unknown");
  }

  let policyEntry: SuitePolicyEntry | null = null;
  try {
    policyEntry = suitePolicyForRepo(repoId);
  } catch {
    t.suitePolicy = { result: "refused", suite: null, command: null, reason: "suite-policy-invalid" };
    stop(1, "suite-policy-invalid");
  }

  let changedPaths: string[] | null = null;
  if (hasPathRules || policyEntry !== null) {
    const refuseDiff = (): never => {
      if (policyEntry !== null) {
        t.suitePolicy = { result: "refused", suite: policyEntry.suite, command: policyEntry.command, reason: "suite-diff-unreadable" };
        stop(1, "suite-diff-unreadable");
      }
      stop(1, "bar-diff-unreadable");
    };
    let rawDiff = "";
    try {
      rawDiff = git(repo, ["diff", "--name-only", "--no-renames", "-z", record.baseSha + "^{commit}", prHead + "^{commit}"]);
    } catch {
      refuseDiff();
    }
    if (rawDiff === "") {
      changedPaths = [];
    } else {
      if (!rawDiff.endsWith("\0")) refuseDiff();
      const rawPaths = rawDiff.slice(0, -1).split("\0");
      if (rawPaths.some((p) => p === "")) refuseDiff();
      changedPaths = rawPaths;
    }
  }

  if (baseResolved !== null && changedPaths !== null) {
    const effective = resolveBarWithPaths(bars, remote as string, changedPaths);
    if (!effective || effective.invalidPath !== null) stop(1, "bar-incomplete");
    bar = effective.bar;
    t.bar = bar;
  }
  const shared = bar === "shared";

  let decision: SuitePolicyDecision;
  try {
    decision = evaluateSuitePolicy(repoId, changedPaths);
  } catch {
    t.suitePolicy = {
      result: "refused",
      suite: policyEntry?.suite ?? null,
      command: policyEntry?.command ?? null,
      reason: "suite-policy-invalid",
    };
    stop(1, "suite-policy-invalid");
  }

  t.suitePolicy = {
    result: decision.required ? "required" : "omitted",
    suite: decision.suite,
    command: decision.command,
    reason: decision.reason,
  };
  // Contract rows in order, for the log. Set once the bar and suite policy are known.
  t.rowIds = [...(decision.required ? ["suite"] : []), ...(roster as string[]).map((name) => "judge-" + name), ...(shared ? ["owner-intent"] : [])];

  const reviews: unknown[] = Array.isArray(record.reviews) ? record.reviews : [];
  for (const r of reviews) if (!isObj(r) || !roster.includes(r.name)) t.notes.push("extra-review");

  const isFull = isObj(record.reviewSource) && record.reviewSource.kind === "full";
  let ownerRaw: string | null = null;
  let ownerItem: Obj | null = null;
  let intentSha: string | null = null;
  let ownerNamer: Namer | null = null;
  if (shared) {
    const hasWorkflowId = record.workflowId !== undefined && record.workflowId !== null;
    const hasIntent = record.approvedIntentSha !== undefined && record.approvedIntentSha !== null;
    // Checks run in kernel order, one cause each. The workflowId check applies to full records only.
    if (isFull && hasWorkflowId && (typeof record.workflowId !== "string" || !WORKFLOW_ID.test(record.workflowId))) {
      stop(2, "bad-workflow-id");
    }
    // A valid sha always names the owner row's text. A malformed one is refused only in the full+workflowId branch.
    const validIntent = hasIntent && typeof record.approvedIntentSha === "string" && DIGEST.test(record.approvedIntentSha);
    if (validIntent) intentSha = record.approvedIntentSha;
    if (!isFull) {
      // Adopt (and any other non-full shape): the owner-ref walk names the card, or leaves the row unresolved.
      ownerNamer = resolveOwnerRef(t, record, recordPath);
    } else if (!hasWorkflowId) {
      noteRow(t, "owner-intent", "missing-workflow-id");
    } else if (!hasIntent) {
      noteRow(t, "owner-intent", "missing-intent-sha");
    } else {
      if (!validIntent) stop(2, "bad-intent-sha");
      ownerNamer = { workflowId: record.workflowId, rule: "plan" };
      t.ownerRef = { status: "resolved", hop: 0, rule: "plan", workflow_id: record.workflowId, path: path.basename(recordPath) };
    }
  }

  // Judge rows: one per roster name. A duplicate or missing review leaves the row with no evidence.
  const judges: Obj[] = [];
  for (const name of roster as string[]) {
    const row = "judge-" + name;
    const matches = reviews.filter((r) => isObj(r) && r.name === name) as Obj[];
    if (matches.length === 0) {
      noteRow(t, row, "no-review");
      continue;
    }
    if (matches.length > 1) {
      noteRow(t, row, "duplicate-review");
      continue;
    }
    const r = matches[0];
    // Causes are noted in the kernel's check order (author, complete, stale, verdict); the first one noted wins.
    const item: Obj = { row, kind: "judge", producer: name, head: record.head, citations: [], legacy: true };
    if (name === AUTHOR) noteRow(t, row, "author-produced");
    // failed:true is a failing review. It reaches the kernel as a fail verdict, so the row is violated (approved plan, proof 4).
    const failed = r.failed === true;
    const verdict = failed ? "fail" : r.verdict === "pass" ? "pass" : r.verdict === "fail" ? "fail" : undefined;
    if (verdict !== undefined) item.verdict = verdict;
    // A pass whose diff went through cutText is unproven. Only diffCut:false counts as an uncut diff.
    if (verdict === "pass" && r.diffCut !== false) {
      item.complete = false;
      noteRow(t, row, "judge-diff-cut");
    }
    if (record.head !== prHead) noteRow(t, row, "judge-stale");
    if (failed) noteRow(t, row, "judge-failed");
    if (verdict === undefined) noteRow(t, row, "no-verdict");
    judges.push(item);
  }

  const evidence: Obj[] = [];
  if (decision.required) {
    const spec: SuiteSpec = {
      suite: decision.suite as string,
      command: decision.command as string,
      parser: decision.parser as string,
    };
    const suite = suiteEvidence(t, record, prHead, tree, spec);
    if (suite !== null) evidence.push(suite);
  } else if (record.suiteProof !== undefined && record.suiteProof !== null) {
    // Outside scope, no suite row is added, but any claimed receipt is still validated and refused if invalid.
    suiteEvidence(t, record, prHead, tree, defaultSuiteSpec());
    if (t.rows.has("suite")) {
      t.rowIds.unshift("suite");
      stop(1, t.rows.get("suite") as string);
    }
  }
  evidence.push(...judges);

  let waiverEntries: WaiverLedgerRef[] = [];
  if (t.chainDigest !== null) {
    const liveSource = shared
      ? (ownerNamer !== null ? ownerNamer.workflowId : null)
      : resolvePersonalSource(record, recordPath);
    if (liveSource === null) stop(1, "chain-source-unresolved");
    t.chainSource = liveSource;
    const liveIntentSha = shared ? intentSha : null;
    const ledger = readChainLedger(liveSource, t.chainDigest, liveIntentSha, shared);
    if (a["--chain"] !== undefined) verifyChainFileAgainstLedger(a["--chain"], ledger);
    waiverEntries = ledger
      .filter((e) => e.type === "waive")
      .map((e) => ({ row: e.row, head: e.head, owner_ref: e.owner_ref, card_ref: e.card_ref }));
    t.waiverRefs = waiverEntries.map((w) => w.card_ref);
    precheckWaiversInStore(waiverEntries);
  }

  // Staging dir inside --out. Created only now, so every refusal above leaves --out untouched.
  fs.mkdirSync(outDir, { recursive: true });
  t.stage = fs.mkdtempSync(path.join(outDir, ".record-"));

  if (ownerNamer !== null || waiverEntries.length > 0) {
    const owner = exportOwnerAnswers(t, ownerNamer, waiverEntries, t.stage);
    ownerRaw = owner.raw;
    ownerItem = owner.item;
  }
  if (ownerItem !== null) evidence.push(ownerItem);

  const rows: Obj[] = [];
  if (decision.required && decision.suite !== null) {
    rows.push({
      id: "suite",
      text_sha256: sha256("Suite " + decision.suite + " passes with zero skips."),
      source: SOURCE,
      scope: "standing",
      proof: { kind: "static" },
    });
  }
  for (const name of roster as string[]) {
    rows.push({
      id: "judge-" + name, text_sha256: sha256("Reviewer " + name + " passes the change."), source: SOURCE,
      scope: "standing", proof: { kind: "judge", legacy_review_ok: true },
    });
  }
  if (shared) {
    const text = intentSha ?? sha256("No approved intent recorded.");
    rows.push({ id: "owner-intent", text_sha256: text, source: SOURCE, scope: "owner", proof: { kind: "owner" } });
  }

  // Rulings from the change record go through kernel.ts. Any refusal stops the run before anything is written.
  let contract: Contract = { schema: 1, not_rows: [], rows, rulings: [] };
  if (record.rulings !== undefined) {
    if (!Array.isArray(record.rulings)) stop(2, "bad-rulings");
    for (const entry of record.rulings) {
      const res = addRuling(contract, entry);
      if (!res.ok && res.reason === "decision-scope") stop(1, "ruling-decision-scope");
      if (!res.ok) stop(2, "bad-rulings");
      contract = res.contract;
    }
  }
  t.contractSha256 = contractDigest(contract);
  const target = { head: prHead, tree, base: record.baseSha, author: AUTHOR };
  const files: Files = {
    "contract.json": JSON.stringify(contract, null, 2) + "\n",
    "evidence.json": JSON.stringify(evidence, null, 2) + "\n",
    "target.json": JSON.stringify(target, null, 2) + "\n",
    "owner-answers.json": ownerRaw ?? JSON.stringify({ schema: 1, answers: [] }) + "\n",
    mode: t.mode,
  };
  if (decision.required && t.rows.has("suite") && decision.command) {
    console.error("HINT suite: run " + decision.command);
  }
  return files;
}

function writeLog(t: Trace, code: number, cause: string | null, started: number): void {
  const outcome = ["pass", "refused", "bad-input", "execution-failure"][code] ?? "execution-failure";
  const line = {
    utc: new Date().toISOString(),
    action_id: process.env.OBL_ACTION_ID || null,
    run_id: process.env.OBL_RUN_ID || null,
    record: t.record,
    pr_head: t.prHead,
    repo: t.repo,
    base: t.base,
    tree: t.tree,
    bar: t.bar,
    mode: t.mode,
    suite_policy: t.suitePolicy,
    exit: code,
    outcome,
    cause,
    duration_ms: Date.now() - started,
    rows: t.rowIds.map((row) => ({ row, cause: t.rows.get(row) ?? null })),
    notes: t.notes,
    owner_ref: t.ownerRef,
    operation: t.operation,
    chain_digest: t.chainDigest,
    chain_source: t.chainSource,
    waiver_refs: t.waiverRefs,
    exported_answer_count: t.exportedAnswerCount,
    unrelated_answer_count: t.unrelatedAnswerCount,
    contract_sha256: t.contractSha256,
  };
  const dir = path.join(stateHome(), "agent-harness");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.appendFileSync(path.join(dir, "obl-record.jsonl"), JSON.stringify(line) + "\n");
}

function cleanup(t: Trace): void {
  if (t.stage !== null) fs.rmSync(t.stage, { recursive: true, force: true });
  if (t.madeOut && t.outDir !== null) {
    try {
      fs.rmdirSync(t.outDir);
    } catch {
      // Not empty or already gone: leave it.
    }
  }
}

function main(): number {
  const started = Date.now();
  const t: Trace = {
    record: null, prHead: null, repo: null, base: null, tree: null, bar: null, mode: null,
    suitePolicy: null, rows: new Map(), rowIds: [], notes: [], outDir: null, madeOut: false, stage: null, ownerRef: null,
    operation: "record", chainDigest: null, chainSource: null, waiverRefs: [], exportedAnswerCount: 0, unrelatedAnswerCount: 0, contractSha256: null,
  };
  let code = 0;
  let cause: string | null = null;
  let files: Files | null = null;
  try {
    files = decide(process.argv.slice(2), t);
  } catch (err) {
    if (err instanceof Stop) {
      code = err.code;
      cause = err.cause;
    } else {
      code = 3;
      cause = "internal";
    }
  }
  try {
    writeLog(t, code, cause, started);
  } catch {
    code = 3;
    cause = "log-write";
    files = null;
  }
  if (code === 0 && files !== null && t.outDir !== null && t.stage !== null) {
    for (const [name, text] of Object.entries(files)) fs.writeFileSync(path.join(t.stage, name), text);
    for (const name of Object.keys(files)) fs.renameSync(path.join(t.stage, name), path.join(t.outDir, name));
    fs.rmSync(t.stage, { recursive: true, force: true });
    console.log("OK inputs written to " + t.outDir);
    return 0;
  }
  cleanup(t);
  const label = code === 1 ? "BLOCKED" : code === 2 ? "BAD-INPUT" : "FAILED";
  console.log(label + " " + (cause ?? "unknown"));
  return code;
}

const entry = process.argv[1] ?? "";
if (entry.endsWith("record.ts")) process.exitCode = main();
