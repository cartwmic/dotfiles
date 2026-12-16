// Turns one change record into the four inputs `obl evaluate` takes: contract.json, evidence.json,
// target.json and owner-answers.json. Rows come from a fixed template; the record supplies evidence only.
// This run covers full records (reviewSource.kind "full"). Adopt and inherited records get the same rows
// with no owner evidence (the owner-ref walk is a later piece).
//
// Usage: node --experimental-strip-types record.ts --record <file> --pr-head <sha> --out <dir> [--repo <dir>]
// Exit 0: inputs written. 1: BLOCKED <cause> (refused whole). 2: BAD-INPUT <cause>. 3: FAILED <cause> (execution failure).
// On any non-zero exit nothing is written to --out.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { loadBars, resolveBar } from "../seats/load-bars.ts";

const SUITE = "tests/t3-workflows";
const PARSER = "unittest-counted";
const SUITE_COMMAND = "scripts/ci-suite tests/t3-workflows";
const PASSING = ["pass", "hit", "hit-after-wait"];
const AUTHOR = "change-builder";
const MODES = ["report", "enforce"];
const FLAGS = ["--record", "--pr-head", "--out", "--repo"];
const REQUIRED = ["--record", "--pr-head", "--out"];
const SHA40 = /^[0-9a-f]{40}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const WORKFLOW_ID = /^[A-Za-z0-9_-]{1,128}$/;
const SOURCE = "record.ts";
const PLAN_ROUNDS = 9;

type Obj = Record<string, any>;
type Files = Record<string, string>;
type Trace = {
  record: string | null;
  prHead: string | null;
  bar: string | null;
  mode: string | null;
  rows: Map<string, string>;
  rowIds: string[];
  notes: string[];
  outDir: string | null;
  madeOut: boolean;
  stage: string | null;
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
function suiteEvidence(t: Trace, record: Obj, prHead: string, tree: string): Obj | null {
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
    return suiteItem(prHead, tree, record.baseSha, 1, 0);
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
    !isObj(pair) || pair.suite !== SUITE || !Array.isArray(pair.legs) || pair.legs.length !== 2 ||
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
    const shaped = isObj(top) && top.ok === true && top.key === leg.key && top.suite === SUITE && top.tree === pair.tree &&
      inputs !== null && inputs.head === pair.head && inputs.tree === pair.tree &&
      rec !== null && Number.isInteger(rec.exit) && Number.isInteger(rec.skips) && rec.skips >= 0;
    if (!shaped || rec === null || inputs === null) {
      noteRow(t, "suite", "suite-receipt-invalid");
      return null;
    }
    if (inputs.parser !== PARSER || rec.skip_parser !== PARSER) {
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
  return suiteItem(pair.head, pair.tree, pair.base, allZero ? 0 : 1, skipped);
}

function suiteItem(head: string, tree: string, base: string, exit: number, skipped: number): Obj {
  return { row: "suite", kind: "static", producer: "suite-proof", command: SUITE_COMMAND, head, tree, base, status: "ok", exit, skipped };
}

// Owner evidence: the owner-answers command copies the T3 cards; this function decides which card is the plan approval.
function ownerEvidence(t: Trace, workflowId: string, stage: string): { item: Obj | null; raw: string | null } {
  const store = process.env.OBL_T3_STORE || path.join(os.homedir(), ".t3", "userdata", "statev2.sqlite");
  if (kindOf(store) !== "file") stop(3, "t3-store-missing");
  const refs = ["approve-plan", ...Array.from({ length: PLAN_ROUNDS }, (_, i) => "approve-plan-o" + (i + 1))]
    .map((name) => "t3:" + workflowId + ":" + name);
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
    return { item: null, raw };
  }
  return { item: { row: "owner-intent", kind: "owner", producer: "owner-answers", owner_ref: best.ref }, raw };
}

function decide(argv: string[], t: Trace): Files {
  t.mode = readMode();
  const a = parseArgs(argv);
  t.record = path.basename(a["--record"] ?? "");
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
  const resolved = remote ? resolveBar(bars, remote) : null;
  if (resolved === null) t.notes.push("bar-unknown");
  const bar = resolved ?? "shared";
  t.bar = bar;
  const shared = bar === "shared";
  // The owner row's rows, in contract order, for the log. Set once the bar is known.
  t.rowIds = ["suite", ...(roster as string[]).map((name) => "judge-" + name), ...(shared ? ["owner-intent"] : [])];

  const reviews: unknown[] = Array.isArray(record.reviews) ? record.reviews : [];
  for (const r of reviews) if (!isObj(r) || !roster.includes(r.name)) t.notes.push("extra-review");

  const isFull = isObj(record.reviewSource) && record.reviewSource.kind === "full";
  let ownerRaw: string | null = null;
  let ownerItem: Obj | null = null;
  let intentSha: string | null = null;
  let ownerReady = false;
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
      noteRow(t, "owner-intent", "owner-ref-unresolved");
    } else if (!hasWorkflowId) {
      noteRow(t, "owner-intent", "missing-workflow-id");
    } else if (!hasIntent) {
      noteRow(t, "owner-intent", "missing-intent-sha");
    } else {
      if (!validIntent) stop(2, "bad-intent-sha");
      ownerReady = true;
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
  const suite = suiteEvidence(t, record, prHead, tree);
  if (suite !== null) evidence.push(suite);
  evidence.push(...judges);

  // Staging dir inside --out. Created only now, so every refusal above leaves --out untouched.
  fs.mkdirSync(outDir, { recursive: true });
  t.stage = fs.mkdtempSync(path.join(outDir, ".record-"));

  if (ownerReady) {
    const owner = ownerEvidence(t, record.workflowId, t.stage);
    ownerRaw = owner.raw;
    ownerItem = owner.item;
  }
  if (ownerItem !== null) evidence.push(ownerItem);

  const rows: Obj[] = [
    { id: "suite", text_sha256: sha256("Suite tests/t3-workflows passes with zero skips."), source: SOURCE, scope: "standing", proof: { kind: "static" } },
  ];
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

  const contract = { schema: 1, not_rows: [], rows };
  const target = { head: prHead, tree, base: record.baseSha, author: AUTHOR };
  const files: Files = {
    "contract.json": JSON.stringify(contract, null, 2) + "\n",
    "evidence.json": JSON.stringify(evidence, null, 2) + "\n",
    "target.json": JSON.stringify(target, null, 2) + "\n",
    "owner-answers.json": ownerRaw ?? JSON.stringify({ schema: 1, answers: [] }) + "\n",
    mode: t.mode,
  };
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
    bar: t.bar,
    mode: t.mode,
    exit: code,
    outcome,
    cause,
    duration_ms: Date.now() - started,
    rows: t.rowIds.map((row) => ({ row, cause: t.rows.get(row) ?? null })),
    notes: t.notes,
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
  const t: Trace = { record: null, prHead: null, bar: null, mode: null, rows: new Map(), rowIds: [], notes: [], outDir: null, madeOut: false, stage: null };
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
