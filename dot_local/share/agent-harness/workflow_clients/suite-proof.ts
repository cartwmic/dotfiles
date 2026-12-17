// The native host path for the workflow suite's proof: `scripts/ci-suite tests/t3-workflows` on cartwmic/dotfiles.
// The host expands that one selector into two change shards, 1/2 and 2/2. It runs one receipt wrapper for each shard at the
// same time, inside one deadline, and accepts the run only when both legs agree with what the host sent: exit, receipt,
// kgate worker record, raw output and shard report. The accepted pair is stored by its digest in private host state.
// No shell, no fallback, no retry. This is transport provenance only: a pass is not independent review, quorum or approval.
import { execFile } from "node:child_process";
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const REPO = "cartwmic/dotfiles";
const SUITE = "tests/t3-workflows";
// The skip parser for this suite. It needs the explicit `OK (skipped=N)` line; a bare OK is refused.
const PARSER = "unittest-counted";
const VERIFY = "scripts/ci-suite tests/t3-workflows";
const WATCHES = ["scripts/ci-par.py", "scripts/ci-suite", "tests/t3-workflows"];

export interface SuitePolicyEntry {
  repo: string;
  suite: string;
  command: string;
  parser: string;
  prefixes: readonly string[];
  exactPaths: readonly string[];
}

export interface SuitePolicyDecision {
  required: boolean;
  repo: string;
  suite: string | null;
  command: string | null;
  parser: string | null;
  reason: string;
}

export interface SuiteSpec {
  suite: string;
  command: string;
  parser: string;
}

// Single installed applicability policy shared by the suite producer and the obligation record adapter.
const SUITE_POLICIES: readonly SuitePolicyEntry[] = [
  {
    repo: REPO,
    suite: SUITE,
    command: VERIFY,
    parser: PARSER,
    prefixes: [
      "dot_t3/workflows/",
      "dot_local/share/agent-harness/workflow_clients/",
      "dot_local/share/agent-harness/obligation_kernel/",
      "tests/t3-workflows/",
    ],
    exactPaths: ["scripts/ci-suite", "scripts/ci-par.py"],
  },
];

export function defaultSuiteSpec(): SuiteSpec {
  return { suite: SUITE, command: VERIFY, parser: PARSER };
}

function validatePolicies(policies: readonly SuitePolicyEntry[]): void {
  if (!Array.isArray(policies)) throw new Error("suite-policy-invalid");
  const seen = new Set<string>();
  for (const entry of policies) {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry)) throw new Error("suite-policy-invalid");
    const repo = typeof entry.repo === "string" ? entry.repo.trim().toLowerCase() : "";
    if (!/^[^/\s]+\/[^/\s]+$/.test(repo) || seen.has(repo)) throw new Error("suite-policy-invalid");
    seen.add(repo);
    if (typeof entry.suite !== "string" || entry.suite.trim() === "") throw new Error("suite-policy-invalid");
    if (typeof entry.command !== "string" || entry.command.trim() === "") throw new Error("suite-policy-invalid");
    if (typeof entry.parser !== "string" || entry.parser.trim() === "") throw new Error("suite-policy-invalid");
    if (!Array.isArray(entry.prefixes) || !Array.isArray(entry.exactPaths)) throw new Error("suite-policy-invalid");
    if (!entry.prefixes.every((p) => typeof p === "string" && p !== "") ||
        !entry.exactPaths.every((p) => typeof p === "string" && p !== "")) {
      throw new Error("suite-policy-invalid");
    }
    if (entry.prefixes.length === 0 && entry.exactPaths.length === 0) throw new Error("suite-policy-invalid");
  }
}

export function suitePolicyForRepo(repo: string): SuitePolicyEntry | null {
  validatePolicies(SUITE_POLICIES);
  const norm = String(repo ?? "").trim().toLowerCase();
  if (!norm) return null;
  return SUITE_POLICIES.find((entry) => entry.repo.toLowerCase() === norm) ?? null;
}

export function pathMatchesSuitePolicy(entry: SuitePolicyEntry, filePath: string): boolean {
  return entry.exactPaths.includes(filePath) || entry.prefixes.some((prefix) => filePath.startsWith(prefix));
}

export function evaluateSuitePolicy(repo: string, changedPaths: readonly string[] | null): SuitePolicyDecision {
  const norm = String(repo ?? "").trim().toLowerCase();
  const entry = suitePolicyForRepo(norm);
  if (entry === null) {
    return { required: false, repo: norm, suite: null, command: null, parser: null, reason: "repo-not-in-policy" };
  }
  if (changedPaths === null || !Array.isArray(changedPaths) || !changedPaths.every((p) => typeof p === "string")) {
    throw new Error("suite-diff-unreadable");
  }
  if (changedPaths.some((p) => pathMatchesSuitePolicy(entry, p))) {
    return { required: true, repo: entry.repo, suite: entry.suite, command: entry.command, parser: entry.parser, reason: "matched-path" };
  }
  return { required: false, repo: entry.repo, suite: null, command: null, parser: null, reason: "no-matching-paths" };
}

const PASSING = ["pass", "hit", "hit-after-wait"];
const RESULT_KEYS = "exit,key,ok,outcome,reasons,suite,tree";
const SHARD_KEYS = ["shard", "discovered", "assigned", "executed", "excluded", "public"];
const COMMIT = /^[0-9a-f]{40}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const POD = /^kgate-[0-9]+-[0-9]+$/;
const RAN = /^Ran ([0-9]+) tests in [0-9]+\.[0-9]{3}s$/;
const RECEIPT_TAG = Buffer.from("OBL-RECEIPT ");
const SAFE_SHELL = /^[A-Za-z0-9_@%+=:,./-]+$/;

// The two shards. The host alone expands the one selector into these two exact commands.
const SHARDS = ["1/2", "2/2"] as const;
type Shard = (typeof SHARDS)[number];
// The one test left out of the proof. It needs a live notice, so it runs on neither leg.
const EXCLUDED_LIVE = "test_vouch_workflow.VouchConverges.test_live_a_non_converging_stop_sends_a_real_notice_to_the_coordinator_thread";
// The six public fixtures. Across both legs, each must run exactly once.
const PUBLIC_FIXTURE_IDS = [
  "test_vouch_workflow.VouchConverges.test_the_recorded_ci_speed_and_pr_triage_reports_through_the_workflow",
  "test_vouch_workflow.VouchRecordedRepair.test_a_the_recorded_pr_triage_precision_and_facts_reports_apply_three_send_facts_two_and_skip_the_conflict_loser",
  "test_vouch_workflow.VouchRecordedRepair.test_a_the_recorded_pr_triage_precision_report_is_applied_by_code_on_line_59_and_no_repairer_starts",
  "test_vouch_workflow.VouchRecordedRepair.test_b_the_recorded_pr_triage_recall_report_reaches_the_repairer_with_its_words_and_code_applies_nothing",
  "test_vouch_workflow.VouchRecordedRepair.test_c_the_recorded_requirements_round_puts_back_an_edit_on_an_uncited_line",
  "test_vouch_workflow.VouchRecordedRepair.test_the_recorded_requirements_round_applies_nine_by_code_sends_seven_and_lists_five_recall_items_with_no_anchor",
];

export function suiteBudgetMs(timeoutMs: number): number {
  return Math.min(timeoutMs, 120_000);
}

export function suiteOverrun(elapsedMs: number, budgetMs: number): string {
  return `Trust Fast CI owns ${SUITE}. It took ${elapsedMs} ms and missed the ${budgetMs} ms budget set by suiteBudgetMs.`;
}

// Keep unrelated checks (including individual modules) on their own path. Never retry a suite variant via sh.
export function suiteRoute(repo: string, command: string): "native" | "refuse" | "shell" {
  const entry = suitePolicyForRepo(repo);
  if (entry && command === entry.command) return "native";
  const plain = command.replace(/['"\\]/g, "");
  if (/tests\/t3-workflows\/?(?:$|[\s;&|)<>])/.test(plain)) return "refuse";
  if (plain.includes("ci-suite") && (plain.includes(SUITE) || /[*?\[\]{}$]/.test(plain) || plain.includes("`"))) return "refuse";
  return "shell";
}

interface SuiteProofInput {
  workDir: string;
  head: string;
  base: string;
  timeoutMs: number;
  runId: string;
  stage: string;
}

// Only checked proofs get a reference. For the two-shard proof, `key` is the digest of the pair record, which names both legs.
// Reuse does not turn a commit author or a runner digest into a judge identity.
export interface SuiteReference {
  key: string;
  bindingSha256: string;
  receiptSha256: string;
  gitTree: string;
  outcome: string;
  reused: boolean;
  skipped: number;
  pod: string;
  node: string;
  actionId: string;
  runId: string;
  stage: string;
}

interface Capture {
  code: number;
  detail: string;
  timedOut: boolean;
  elapsedMs: number;
  tail: string;
  suiteProof?: SuiteReference;
}

interface Tools {
  wrapper: string;
  helper: string;
  kgate: string;
  runner: string;
}

// What the host pins once per check: the checkout, the reviewed commits, the installed tools and the runner the pods run.
interface Pinned {
  tools: Tools;
  cwd: string;
  head: string;
  base: string;
  tree: string;
  author: string;
  runnerText: string;
  runnerSha: string;
  wrapperSha: string;
  helperSha: string;
  kgateSha: string;
}

interface Ran {
  code: number | null;
  timedOut: boolean;
  stdout: string;
}

interface Launch {
  shard: Shard;
  actionId: string;
  bindingSha256: string;
  bindingFile: string;
}

interface LegRef {
  key: string;
  actionId: string;
  outcome: string;
}

interface ShardReport {
  discovered: string[];
  assigned: string[];
  executed: string[];
  excluded: string[];
  publicIds: string[];
  ran: number;
}

// What one shard's readback proves, checked from disk.
interface LegEvidence {
  shard: Shard;
  deadlineOff: boolean;
  key: string;
  actionId: string;
  outcome: string;
  bindingSha256: string;
  receiptSha256: string;
  pod: string;
  node: string;
  outputBytes: number;
  outputSha256: string;
  watch: string;
  report: ShardReport;
}

// One leg as the pair record stores it. The record lists the legs in shard order.
interface PairLeg {
  shard: Shard;
  key: string;
  actionId: string;
  outcome: string;
  reused: boolean;
  bindingSha256: string;
  receiptSha256: string;
  pod: string;
  node: string;
  outputBytes: number;
  outputSha256: string;
}

// The pair record, stored as <state>/agent-ops/suite-pairs/<sha256 of its bytes>.json.
interface PairRecord {
  schema: number;
  suite: string;
  runId: string;
  stage: string;
  actionId: string;
  head: string;
  base: string;
  tree: string;
  legs: PairLeg[];
}

interface JobRecord {
  errors: string[];
  node: string;
  output?: Buffer;
  receipt?: Record<string, unknown>;
}

type LegRun = { ok: true; key: string; outcome: string } | { ok: false; reason: string; timedOut: boolean };

type Readback = { errors: string[]; leg?: LegEvidence };

const sha256 = (data: string | Buffer): string => crypto.createHash("sha256").update(data).digest("hex");
const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const obj = (v: unknown): Record<string, unknown> => (isObject(v) ? v : {});
const same = (a: unknown, b: unknown): boolean => JSON.stringify(a) === JSON.stringify(b);
const isIdList = (v: unknown): v is string[] =>
  Array.isArray(v) && v.every((x, i) => typeof x === "string" && (i === 0 || (v[i - 1] as string) < x));

/** Same keys and same values, in any order. Python dict equality works this way too. */
function sameMap(a: unknown, b: unknown): boolean {
  if (!isObject(a) || !isObject(b)) return false;
  const keys = Object.keys(a).sort();
  return same(keys, Object.keys(b).sort()) && keys.every((k) => a[k] === b[k]);
}

/** A watch map as one string, keys sorted, so two legs compare by content. */
const canonicalWatch = (w: Record<string, unknown>): string => JSON.stringify(Object.keys(w).sort().map((k) => [k, w[k]]));

function countOf(buf: Buffer, needle: Buffer): number {
  let found = 0;
  for (let at = buf.indexOf(needle); at >= 0; at = buf.indexOf(needle, at + needle.length)) found++;
  return found;
}

/** Python's shlex.quote. The pod's command line is shlex.join of its argv, so the match must be exact. */
function shq(s: string): string {
  return s === "" ? "''" : SAFE_SHELL.test(s) ? s : "'" + s.split("'").join("'\"'\"'") + "'";
}

const shellJoin = (argv: string[]): string => argv.map(shq).join(" ");

/** One git call with no shell. `code` is -1 when git cannot run. */
function git(cwd: string, args: string[]): Promise<{ code: number; out: string }> {
  return new Promise((resolve) => {
    execFile("git", ["-C", cwd, ...args], { encoding: "utf8", timeout: 30_000 }, (err, stdout) => {
      resolve(err ? { code: typeof err.code === "number" ? err.code : -1, out: "" } : { code: 0, out: String(stdout) });
    });
  });
}

function realOrEmpty(p: string): Promise<string> {
  return fs.promises.realpath(p).catch(() => "");
}

/** The state folder, as suite-receipt computes it: XDG_STATE_HOME when set and not empty, else ~/.local/state. */
function stateHome(): string {
  return process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state");
}

function statePath(...parts: string[]): string {
  return path.join(stateHome(), "agent-ops", ...parts);
}

const logFile = (): string => statePath("suite-receipts.jsonl");
const receiptFile = (key: string): string => statePath("suite-receipts", key + ".json");
const digestedPath = (folder: string, digest: string): string => statePath(folder, digest + ".json");

/** The kgate state folder, where each pod's log row and job bytes are kept. */
function kgateDir(): string {
  return path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state"), "kgate");
}

function installedTools(): Tools {
  const root = path.join(os.homedir(), ".local");
  const kernel = path.join(root, "share", "agent-harness", "obligation_kernel");
  return {
    wrapper: path.join(kernel, "proof_receipt.py"),
    helper: path.join(root, "bin", "suite-receipt"),
    kgate: path.join(root, "bin", "kgate"),
    runner: path.join(kernel, "proof_run.py"),
  };
}

function inside(parent: string, child: string): boolean {
  const rel = path.relative(parent, child);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

/** A JSON record named by its digest, in a folder of private host state and never in the checkout. A file already there must hash to its name. */
async function writeBinding(text: string, digest: string, workReal: string, folder = "suite-bindings"): Promise<string> {
  const dir = statePath(folder);
  if (!path.isAbsolute(dir) || inside(workReal, dir)) throw new Error("invalid state location");
  await fs.promises.mkdir(dir, { recursive: true, mode: 0o700 });
  const dirReal = await fs.promises.realpath(dir);
  if (inside(workReal, dirReal)) throw new Error("the state folder is inside the checkout");
  const file = path.join(dirReal, `${digest}.json`);
  try {
    await fs.promises.writeFile(file, text, { mode: 0o600, flag: "wx" });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
    if ((await fs.promises.realpath(file)) !== file || sha256(await fs.promises.readFile(file)) !== digest) throw new Error("the state file does not hash to its name");
  }
  return file;
}

// Require a complete boundary before launch and after the wrapper returns, including on cache hits.
async function logSize(): Promise<number> {
  const file = await fs.promises.open(logFile(), "r").catch((e) => {
    if (e.code !== "ENOENT") throw e;
    return null;
  });
  if (!file) return 0;
  try {
    const { size } = await file.stat();
    if (size && (await file.read(Buffer.alloc(1), 0, 1, size - 1)).buffer[0] !== 10) throw new Error("torn log");
    return size;
  } finally {
    await file.close();
  }
}

/** The rows for one action, read from the log at or after `offset`. Offset 0 reads the whole log. */
async function newRows(offset: number, actionId: string): Promise<Array<Record<string, unknown>>> {
  const file = await fs.promises.open(logFile(), "r");
  try {
    const length = (await file.stat()).size - offset;
    if (length <= 0) return [];
    const data = Buffer.alloc(length);
    const { bytesRead } = await file.read(data, 0, length, offset);
    if (bytesRead !== length || data[length - 1] !== 10) return [];
    return data.toString("utf8", 0, length - 1).split("\n").filter((line) => line.includes(actionId))
      .map((line) => obj(JSON.parse(line))).filter((r) => r.run === actionId);
  } finally {
    await file.close();
  }
}

// Execute the checked bytes even if the installed file changes between preparation and launch.
const PINNED_WRAPPER = `
import argparse, hashlib, json, os, secrets, sys, tempfile, time
from pathlib import Path

started = time.monotonic()
digest, path, helper_digest, *args = sys.argv[1:]
# Recover labels even before the shared parser is available. Ignore command arguments.
labels = argparse.ArgumentParser(add_help=False, exit_on_error=False)
labels.add_argument("--suite")
labels.add_argument("--run")
base = dict(suite=None, run=os.environ.get("SUITE_RECEIPT_RUN") or None, obligation=True)
try:
    opts, _ = labels.parse_known_args(args[:args.index("--")] if "--" in args else args)
    base.update(suite=opts.suite, run=opts.run or base["run"])
except (argparse.ArgumentError, SystemExit):
    pass  # The checked parser decides whether the invocation is valid.


# Neither the wrapper nor the shared helper can be trusted to report its own replacement.
def refused(message, key=None, *, outcome="refused"):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-ops"
    os.umask(0o077)
    failures = state / "suite-receipts" / "obl-failures"
    code = {"refused": 64, "bad-input": 2, "execution-failure": 3}[outcome]
    result = dict(ok=False, outcome=outcome, exit=code, reasons=[message], suite=base["suite"])
    elapsed = round(time.monotonic() - started, 3)
    row = dict(base, utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), sub="run",
               thread=os.environ.get("T3CODE_THREAD_ID") or None, job=os.environ.get("RUN_AND_WAKE_JOB") or None,
               seconds=elapsed, key=key, lane="obl-proof", wall_s=elapsed, starts=0, cpu_util=None,
               deadline_off=os.environ.get("SUITE_RECEIPT_DEADLINE_OFF") == "1")

    def persistence_error():
        result.update(exit=3, outcome="execution-failure", reasons=["cannot persist proof failure"],
                      original=dict(outcome=outcome, exit=code, reason=message))

    def encoded():
        return (json.dumps(dict(row, **result, reason=result["reasons"][0])) + chr(10)).encode()

    target = failures / ((key or "launcher") + "-" + secrets.token_hex(16) + ".json")

    def save():
        try:
            failures.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=failures) as tmp:
                staged = Path(tmp) / "record"
                staged.write_bytes(encoded())
                staged.replace(target)
        except OSError:
            persistence_error()

    # Publish first so even a failed rename is reported in the one append-only action row.
    save()
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (state / "suite-receipts.jsonl").open("ab", buffering=0) as f:
            line = encoded()
            if f.write(line) != len(line):
                raise OSError("short log write")
    except OSError:
        persistence_error()
        save()  # Best effort if both destinations are unavailable.
    return result


def report(result):
    # The outcome is already recorded. A disconnected caller must never create a second failure.
    line = ("OBL-RESULT " + json.dumps(result, sort_keys=True) + chr(10)).encode()
    try:
        if os.write(sys.stdout.fileno(), line) == len(line):
            return result["exit"]
    except BrokenPipeError:
        pass
    return result["exit"] or 3


try:
    source = Path(path).read_bytes()
except OSError:
    sys.exit(report(refused("receipt wrapper unreadable", outcome="execution-failure")))
if hashlib.sha256(source).hexdigest() != digest:
    sys.exit(report(refused("receipt wrapper changed")))
module = {"__name__": "proof_receipt", "__file__": path}
try:
    exec(compile(source, path, "exec"), module)
    result = module["main"](args, helper_digest, refused, base)
except (Exception, SystemExit) as error:
    result = refused("receipt execution failed (%s)" % type(error).__name__, outcome="execution-failure")
sys.exit(report(result))
`;

/** The command for one shard. The two shards differ only in their argv. */
const legInner = (shard: Shard): string[] => ["scripts/ci-suite", "--change-shard", shard, SUITE];
const legArgv = (shard: Shard): string[] => ["kgate", "--cpu", "4", "--mem", "1Gi", "--mem-limit", "1Gi", "--", ...legInner(shard)];

/** The command each pod runs inside the runner. This is the wrapper's own construction, so the pod's log row must show it exactly. */
export function podCommand(shard: Shard, runnerText: string, nonce: string, deadlineOff: boolean): string[] {
  const guard = deadlineOff ? ["--deadline-off"] : [];
  return ["python3", "-I", "-c", runnerText, "--skip-parser", PARSER, "--nonce", nonce, ...guard, ...WATCHES.flatMap((p) => ["--watch", p]), "--", ...legInner(shard)];
}

/** The text of the checked wrapper, for the launcher and the tests. It is the exact bytes the workflow runs. */
export function pinnedWrapper(): string {
  return PINNED_WRAPPER;
}

/** The binding bytes for one shard. Its digest is the key the wrapper checks. */
function bindingText(pin: Pinned, shard: Shard): string {
  return JSON.stringify({
    schema: 1, suite: SUITE, argv: legArgv(shard), head: pin.head, base: pin.base,
    author: pin.author, producer: "proof_run.py:sha256:" + pin.runnerSha, coverage: [SUITE], watches: WATCHES, env: {},
    runner_sha256: pin.runnerSha, wrapper_sha256: pin.wrapperSha, helper_sha256: pin.helperSha, kgate_sha256: pin.kgateSha,
  });
}

// The installed distribution supplies the tools. No component is loaded from the checkout being checked.
async function prepare(input: SuiteProofInput): Promise<Pinned> {
  if (!input.runId || !input.stage || !COMMIT.test(input.head) || !COMMIT.test(input.base)) throw new Error("missing target");
  const work = await fs.promises.realpath(input.workDir);
  const [top, rev, status, base, who] = await Promise.all([
    git(work, ["rev-parse", "--show-toplevel"]),
    git(work, ["rev-parse", "HEAD", "HEAD^{tree}"]),
    git(work, ["status", "--porcelain=v1", "--untracked-files=normal"]),
    git(work, ["merge-base", "--is-ancestor", input.base, input.head]),
    git(work, ["show", "-s", "--format=%an%x00%ae", input.head]),
  ]);
  const [head, tree] = rev.out.trim().split("\n");
  // kgate includes non-ignored untracked files. They would change the shipped tree.
  if (top.code || (await realOrEmpty(top.out.trim())) !== work || rev.code || head !== input.head || !COMMIT.test(tree) ||
      status.code || status.out || base.code || who.code || !who.out.trim()) throw new Error("checkout is not the reviewed tree");
  const tools = installedTools();
  const [wrapper, kgate, runner, helper] = await Promise.all([tools.wrapper, tools.kgate, tools.runner, tools.helper].map(async (file) => {
    const source = await fs.promises.realpath(file);
    if (inside(work, source)) throw new Error("tool in consumer checkout");
    return fs.promises.readFile(source);
  }));
  return {
    tools, cwd: work, head, base: input.base, tree,
    author: "git-author:sha256:" + sha256(head + "\n" + who.out.trim()),
    runnerText: runner.toString("utf8"), runnerSha: sha256(runner),
    wrapperSha: sha256(wrapper), helperSha: sha256(helper), kgateSha: sha256(kgate),
  };
}

/** One wrapper, launched once. Its stdin is closed at once; nothing else is passed in. */
function runWrapper(bin: string, argv: string[], cwd: string, env: NodeJS.ProcessEnv, timeoutMs: number): Promise<Ran> {
  return new Promise((resolve) => {
    const child = execFile(bin, argv, { cwd, env, encoding: "utf8", timeout: timeoutMs, maxBuffer: 1024 * 1024 }, (err, stdout) => {
      resolve({
        code: err ? (typeof err.code === "number" ? err.code : null) : 0,
        timedOut: Boolean(err && err.killed),
        stdout: String(stdout),
      });
    });
    child.stdin?.end();
  });
}

function wrapperArgs(pin: Pinned, shard: Shard): string[] {
  return ["-I", "-c", PINNED_WRAPPER, pin.wrapperSha, pin.tools.wrapper, pin.helperSha, "--suite", SUITE, "--", ...legArgv(shard)];
}

function legEnv(leg: Launch): NodeJS.ProcessEnv {
  return { ...process.env, SUITE_RECEIPT_SKIP_PARSER: PARSER, SUITE_RECEIPT_OBL_INPUT: leg.bindingFile, SUITE_RECEIPT_RUN: leg.actionId };
}

/** The last stdout line, which must be the one OBL-RESULT line, and the output must end in a newline. */
function parseResult(stdout: string): { ok: true; value: Record<string, unknown> } | { ok: false; reason: string } {
  if (!stdout.endsWith("\n")) return { ok: false, reason: "output-not-terminated" };
  const lines = stdout.slice(0, -1).split("\n");
  const marks = lines.filter((l) => l.startsWith("OBL-RESULT "));
  if (marks.length !== 1) return { ok: false, reason: `obl-result-lines-${marks.length}` };
  const last = lines[lines.length - 1];
  if (!last.startsWith("OBL-RESULT ")) return { ok: false, reason: "obl-result-not-last" };
  try {
    const v = JSON.parse(last.slice("OBL-RESULT ".length)) as unknown;
    return isObject(v) ? { ok: true, value: v } : { ok: false, reason: "obl-result-not-object" };
  } catch {
    return { ok: false, reason: "obl-result-not-json" };
  }
}

/** Why the OBL-RESULT does not show a pass for this suite. Empty when it does. */
function resultReasons(v: Record<string, unknown>): string[] {
  const bad: string[] = [];
  const need = (ok: boolean, why: string): void => {
    if (!ok) bad.push(why);
  };
  need(Object.keys(v).sort().join(",") === RESULT_KEYS, "result-fields");
  need(v.ok === true && v.exit === 0, "result-not-passed");
  need(same(v.reasons, []), "result-reasons");
  need(typeof v.outcome === "string" && PASSING.includes(v.outcome), "result-outcome");
  need(v.suite === SUITE, "result-suite");
  need(typeof v.key === "string" && DIGEST.test(v.key), "result-key");
  need(typeof v.tree === "string" && v.tree !== "", "result-tree");
  return bad;
}

/** The runner's receipt line at the end of a pod's output. The receipt is the last line; the output is every byte before it. */
function splitReceipt(stdout: Buffer): { output: Buffer; receipt: Record<string, unknown> } | string {
  if (stdout.length === 0 || stdout[stdout.length - 1] !== 10 || countOf(stdout, RECEIPT_TAG) !== 1) return "receipt-missing-or-repeated";
  const cut = (stdout.length >= 2 ? stdout.lastIndexOf(10, stdout.length - 2) : -1) + 1;
  const line = stdout.subarray(cut, stdout.length - 1);
  if (cut === 0 || !line.subarray(0, RECEIPT_TAG.length).equals(RECEIPT_TAG)) return "receipt-not-last-line";
  let receipt: unknown;
  try {
    receipt = JSON.parse(line.subarray(RECEIPT_TAG.length).toString("utf8"));
  } catch {
    return "receipt-not-json";
  }
  if (!isObject(receipt)) return "receipt-not-object";
  return { output: stdout.subarray(0, cut - 1), receipt };
}

/** The shard's report from its own output. This runs only after the output has matched the receipt's bytes and hash. */
function parseShard(output: Buffer, shard: Shard): ShardReport | string {
  const text = output.toString("utf8");
  if (!text.endsWith("\n")) return "output-not-terminated";
  const lines = text.slice(0, -1).split("\n");
  // Column one is a line that starts with no space. Exactly three such lines may appear, in this order, and no other line may start there.
  // Indented lines are not judged here.
  const top = lines.filter((l) => l !== "" && !/^\s/.test(l));
  if (top.length !== 3 || !top[0].startsWith("CI-SHARD ") || !RAN.test(top[1]) || top[2] !== "OK (skipped=0)") return "shard-lines";
  const payload = top[0].slice("CI-SHARD ".length);
  let parsed: unknown;
  try {
    parsed = JSON.parse(payload);
  } catch {
    return "shard-json";
  }
  // Compact JSON in the agreed key order. Duplicate keys would not survive this comparison.
  if (!isObject(parsed) || payload !== JSON.stringify(parsed) || !same(Object.keys(parsed), SHARD_KEYS)) return "shard-form";
  const { shard: named, discovered, assigned, excluded, public: publicIds, executed } = parsed;
  if (named !== shard || !isIdList(discovered) || !isIdList(assigned) || !isIdList(excluded) || !isIdList(publicIds) || !Array.isArray(executed)) return "shard-lists";
  const ids: string[] = [];
  for (const pair of executed as unknown[]) {
    if (!Array.isArray(pair) || pair.length !== 2 || typeof pair[0] !== "string" || pair[1] !== "ok") return "executed-form";
    ids.push(pair[0]);
  }
  if (!isIdList(ids)) return "executed-lists";
  if (!assigned.every((id) => discovered.includes(id))) return "assigned-outside-discovery";
  if (!assigned.length) return "assigned-empty";
  const excludedHere = assigned.includes(EXCLUDED_LIVE) ? [EXCLUDED_LIVE] : [];
  if (!same(excluded, excludedHere)) return "exclusion-mismatch";
  if (!same(ids, assigned.filter((id) => !excludedHere.includes(id)))) return "executed-not-assigned";
  if (!ids.length) return "executed-empty";
  if (!same(publicIds, PUBLIC_FIXTURE_IDS.filter((id) => ids.includes(id)).sort())) return "public-mismatch";
  const ran = RAN.exec(top[1]);
  if (!ran || Number(ran[1]) !== ids.length) return "ran-count-mismatch";
  return { discovered, assigned, executed: ids, excluded, publicIds, ran: ids.length };
}

/** Why the runner's receipt does not prove this shard: identity, inputs, watches, pod, output bytes, nonce and cgroup. */
export function receiptReasons(top: Record<string, unknown>, pin: Pinned, shard: Shard, key: string, bindingSha: string, output: Buffer, deadlineOff: boolean): string[] {
  const o = obj(top.obl);
  const inputs = obj(o.inputs);
  const watch = obj(inputs.watch);
  const run = obj(o.receipt);
  const bad: string[] = [];
  const need = (ok: boolean, why: string): void => {
    if (!ok) bad.push(why);
  };
  need(top.ok === true && top.key === key && top.suite === SUITE && top.tree === pin.tree && top.rel_cwd === "." && same(top.argv, legArgv(shard)), "receipt-identity");
  need(
    inputs.suite === SUITE && inputs.binding === bindingSha && inputs.head === pin.head && inputs.tree === pin.tree && inputs.parser === PARSER &&
      inputs.cwd === pin.cwd && inputs.rel_cwd === "." && same(inputs.argv, legArgv(shard)) && inputs.runner === pin.runnerSha &&
      inputs.wrapper === pin.wrapperSha && inputs.helper === pin.helperSha && inputs.kgate === pin.kgateSha,
    "receipt-inputs",
  );
  need(same(Object.keys(watch).sort(), WATCHES) && Object.values(watch).every((v) => typeof v === "string" && DIGEST.test(v)) &&
    sameMap(run.watched_before, watch) && sameMap(run.watched_after, watch), "receipt-watches");
  need(typeof o.pod === "string" && POD.test(o.pod) && typeof o.node === "string" && o.node !== "" && run.hostname === o.pod, "receipt-pod");
  need(
    run.ok === true && same(run.reasons, []) && run.exit === 0 && run.skip_parser === PARSER && run.skips === 0 && run.home_removed === true &&
      same(run.cmd, legInner(shard)) && same(run.env_names, []),
    "receipt-run",
  );
  need(typeof run.nonce === "string" && new RegExp("^" + key + "-[0-9a-f]{32}$").test(run.nonce) &&
    (run.runner_sha256 === undefined || run.runner_sha256 === null || run.runner_sha256 === pin.runnerSha), "receipt-nonce-runner");
  need(run.output_bytes === output.length && run.output_sha256 === sha256(output), "receipt-output");
  // The guard settings: the host sends the off flag only when the environment asks for it, and the runner records what it did.
  need(inputs.deadline_off === undefined || inputs.deadline_off === true, "receipt-deadline-inputs");
  need(run.deadline_off === deadlineOff, "receipt-deadline-off");
  need(deadlineOff ? run.deadline_s === null : typeof run.deadline_s === "number" && Number.isFinite(run.deadline_s) && run.deadline_s > 0 && run.deadline_s <= 300, "receipt-deadline-s");
  need(run.env_sha256 === sha256("{}") && typeof run.cgroup === "string" && run.cgroup.trim() !== "" && run.cgroup_sha256 === sha256(run.cgroup), "receipt-cgroup");
  return bad;
}

/** The kgate log rows that name this job. The row is matched by its id. */
async function kgateRows(job: string): Promise<Array<Record<string, unknown>>> {
  const raw = await fs.promises.readFile(path.join(kgateDir(), "log.jsonl"), "utf8");
  return raw.split("\n").filter((line) => line.includes(job)).map((line) => obj(JSON.parse(line)));
}

/** The kgate worker's own records for one pod: its log row and its job bytes. The output is framed and split here, and not yet parsed. */
async function jobRecord(pin: Pinned, shard: Shard, job: string, nonce: string, deadlineOff: boolean): Promise<JobRecord> {
  const refuse = (error: string): JobRecord => ({ errors: [error], node: "" });
  if (!POD.test(job)) return refuse("pod-unproven");
  const rows = (await kgateRows(job).catch(() => [])).filter((r) => r.id === job);
  if (rows.length !== 1) return refuse("job-unreadable");
  const row = rows[0];
  const raw = await fs.promises.readFile(path.join(kgateDir(), job + ".log")).catch(() => null);
  if (!raw) return refuse("job-unreadable");
  const command = podCommand(shard, pin.runnerText, nonce, deadlineOff);
  const node = row.node;
  if (row.ran !== true || row.cleanup !== true || typeof row.exit !== "number" || !Number.isInteger(row.exit) || row.tree !== pin.tree ||
      row.head !== pin.head || row.cwd !== pin.cwd || row.cmd !== shellJoin(command) || typeof node !== "string" || node === "" ||
      row.output !== job + ".log") return refuse("job-mismatch");
  // The pod's start frame announces the exact command. Then comes its output and receipt, then the end frame.
  const start = Buffer.from(`\nkgate[${job}]: running `);
  const peak = Buffer.from(`\nkgate[${job}]: peak `);
  if (countOf(raw, start) !== 1 || countOf(raw, peak) !== 1) return refuse("job-framing");
  const at = raw.indexOf(start);
  const eol = raw.indexOf(10, at + start.length);
  if (eol < 0) return refuse("job-framing");
  let announced: unknown;
  try {
    announced = JSON.parse(raw.subarray(at + start.length, eol).toString("utf8"));
  } catch {
    return refuse("job-framing");
  }
  if (!same(announced, command)) return refuse("job-framing");
  const before = raw.subarray(0, at);
  const tail = raw.subarray(eol + 1);
  const cut = tail.indexOf(peak);
  if (cut < 0 || !before.includes(Buffer.from(`kgate[${job}]: hash ok ${pin.tree}\n`)) ||
      !tail.subarray(cut + peak.length).includes(Buffer.from(`kgate[${job}]: end `))) return refuse("job-incomplete");
  const split = splitReceipt(tail.subarray(0, cut));
  if (typeof split === "string") return refuse(split);
  return { errors: row.exit === 0 ? [] : ["job-failed"], node, output: split.output, receipt: split.receipt };
}

/** Read one shard back from disk: its binding, receipt, action rows, kgate worker record and output. Launches nothing. */
async function readShard(pin: Pinned, shard: Shard, ref: LegRef, rows: Array<Record<string, unknown>>): Promise<Readback> {
  const bindingSha256 = sha256(bindingText(pin, shard));
  const bound = await fs.promises.readFile(digestedPath("suite-bindings", bindingSha256));
  const receiptRaw = await fs.promises.readFile(receiptFile(ref.key));
  const receiptSha256 = sha256(receiptRaw);
  const top = obj(JSON.parse(receiptRaw.toString("utf8")));
  const obl = obj(top.obl);
  const run = obj(obl.receipt);
  const errors: string[] = [];
  if (sha256(bound) !== bindingSha256) errors.push("binding-file-changed");
  const row = rows[0];
  if (rows.length !== 1 || row.sub !== "run" || row.rel_cwd !== "." || row.suite !== SUITE || row.key !== ref.key || row.tree !== pin.tree ||
      row.outcome !== ref.outcome || row.exit !== 0 || row.obligation !== true || !same(row.reasons, [])) errors.push("no unique matching action log");
  const nonce = typeof run.nonce === "string" ? run.nonce : "";
  const job = typeof obl.pod === "string" ? obl.pod : "";
  // The recorded receipt decides the guard setting, never the current environment.
  const deadlineOff = obj(obl.inputs).deadline_off === true;
  const worker = await jobRecord(pin, shard, job, nonce, deadlineOff);
  errors.push(...worker.errors);
  if (worker.output && worker.receipt) {
    if (worker.node !== obl.node) errors.push("worker-node-mismatch");
    if (!same(worker.receipt, run)) errors.push("receipt-not-the-worker-record");
    errors.push(...receiptReasons(top, pin, shard, ref.key, bindingSha256, worker.output, deadlineOff));
  }
  // The output is checked against the receipt above. Only after that does it count as the shard's report.
  if (errors.length || !worker.output) return { errors };
  const report = parseShard(worker.output, shard);
  if (typeof report === "string") return { errors: [report] };
  return {
    errors: [],
    leg: {
      shard, deadlineOff, key: ref.key, actionId: ref.actionId, outcome: ref.outcome, bindingSha256, receiptSha256,
      pod: job, node: String(obl.node), outputBytes: worker.output.length, outputSha256: sha256(worker.output),
      watch: canonicalWatch(obj(obj(obl.inputs).watch)), report,
    },
  };
}

/** Readback that never throws: an unreadable shard is an error on that shard, and the other shard is still judged. */
const readBack = (pin: Pinned, shard: Shard, ref: LegRef, rows: Array<Record<string, unknown>>): Promise<Readback> =>
  readShard(pin, shard, ref, rows).catch((): Readback => ({ errors: ["receipt-binding-or-log-unreadable"] }));

/** Why the two shards do not form one proof: coverage, exclusion, public fixtures, pods, watches and outcomes. */
function crossCheck(a: LegEvidence, b: LegEvidence): string[] {
  const bad: string[] = [];
  const need = (ok: boolean, why: string): void => {
    if (!ok) bad.push(why);
  };
  const [ra, rb] = [a.report, b.report];
  need(same(ra.discovered, rb.discovered), "discovery-differs");
  need(!ra.assigned.some((id) => rb.assigned.includes(id)), "assignments-overlap");
  need(same([...ra.assigned, ...rb.assigned].sort(), ra.discovered), "assignments-do-not-cover-discovery");
  need(same([...ra.excluded, ...rb.excluded], [EXCLUDED_LIVE]), "live-exclusion-not-exactly-once");
  need(same([...ra.executed, ...rb.executed].sort(), ra.discovered.filter((id) => id !== EXCLUDED_LIVE)), "successes-not-discovered-minus-exclusion");
  need(same([...ra.publicIds, ...rb.publicIds].sort(), [...PUBLIC_FIXTURE_IDS].sort()), "public-fixtures-not-six-once");
  need(a.key !== b.key && a.pod !== b.pod, "keys-or-pods-not-distinct");
  need(a.watch === b.watch, "watched-digests-differ");
  // Each shard is cached independently. Both must prove this revision, even when only one was reused.
  need(PASSING.includes(a.outcome) && PASSING.includes(b.outcome), "shard-outcome");
  return bad;
}

const toPairLeg = (e: LegEvidence): PairLeg => ({
  shard: e.shard, key: e.key, actionId: e.actionId, outcome: e.outcome, reused: e.outcome !== "pass",
  bindingSha256: e.bindingSha256, receiptSha256: e.receiptSha256, pod: e.pod, node: e.node,
  outputBytes: e.outputBytes, outputSha256: e.outputSha256,
});

/** The one reference the journal keeps. Its `key` names the pair record. Its pod and node are leg 1/2's, and the record holds both legs. */
function reference(pairKey: string, tree: string, actionId: string, input: SuiteProofInput, legs: PairLeg[]): SuiteReference {
  const reused = legs.every((leg) => leg.reused);
  return {
    key: pairKey,
    bindingSha256: sha256(JSON.stringify(legs.map((leg) => leg.bindingSha256))),
    receiptSha256: sha256(JSON.stringify(legs.map((leg) => leg.receiptSha256))),
    gitTree: tree, outcome: reused ? "hit" : "pass", reused, skipped: 0,
    pod: legs[0].pod, node: legs[0].node, actionId, runId: input.runId, stage: input.stage,
  };
}

const fields = (r: SuiteReference): unknown[] => [r.key, r.bindingSha256, r.receiptSha256, r.gitTree, r.outcome, r.reused, r.skipped, r.pod, r.node, r.actionId, r.runId, r.stage];

/** The pair record named by its digest. Its bytes must hash to the name. */
async function readPair(key: string): Promise<PairRecord | undefined> {
  const raw = await fs.promises.readFile(digestedPath("suite-pairs", key));
  return sha256(raw) === key ? (JSON.parse(raw.toString("utf8")) as PairRecord) : undefined;
}

/** Judge one wrapper's exit and its output, with its own action rows. Runs only after both wrappers have settled. */
function judgeRun(pin: Pinned, ran: Ran, rows: Array<Record<string, unknown>>): LegRun {
  const bad = (reason: string, timedOut = false): LegRun => ({ ok: false, reason, timedOut });
  if (ran.timedOut) return bad("timeout", true);
  if (ran.code === null) return bad("wrapper did not complete");
  const parsed = parseResult(ran.stdout);
  if (ran.code !== 0) {
    if (!parsed.ok) return bad("receipt execution failure, " + parsed.reason);
    const v = parsed.value;
    const failedRun = v.outcome === "fail" || v.outcome === "interrupted";
    const expected = ran.code === 64 ? "refused" : ran.code === 2 ? "bad-input" : ran.code === 3 ? "execution-failure" : null;
    if ((!failedRun && (!expected || v.outcome !== expected)) || v.ok !== false || v.exit !== ran.code ||
        v.suite !== SUITE || !Array.isArray(v.reasons) || !v.reasons.length || (!failedRun && v.reasons.length !== 1) ||
        !v.reasons.every((reason) => typeof reason === "string")) return bad("inconsistent receipt failure result");
    // The failure is recorded for this action. Its row is matched by its id.
    const row = rows[0];
    if (rows.length !== 1 || row.obligation !== true || row.outcome !== v.outcome || row.exit !== ran.code ||
        row.suite !== SUITE || !same(row.reasons, v.reasons) ||
        (failedRun && (v.tree !== pin.tree || row.tree !== pin.tree || typeof v.key !== "string" || !DIGEST.test(v.key) || row.key !== v.key))) {
      return bad("receipt execution failure, missing or inconsistent log");
    }
    return bad(String(v.outcome) + " (wrapper exit " + ran.code + "): " + (v.reasons as string[]).join(", "));
  }
  if (!parsed.ok) return bad(parsed.reason);
  const result = parsed.value;
  const reasons = resultReasons(result);
  if (reasons.length) return bad(reasons.join(", "));
  if (result.tree !== pin.tree) return bad("worker tree differs from reviewed tree");
  return { ok: true, key: String(result.key), outcome: String(result.outcome) };
}

// Verification may resume after a long check-in. Rebuild both bindings and read both legs and the pair record again. Nothing launches.
export function checkSuiteProof(input: SuiteProofInput, sp: SuiteReference): Promise<boolean> {
  return (async () => {
    if (!DIGEST.test(sp.key) || sp.runId !== input.runId || sp.stage !== input.stage || !PASSING.includes(sp.outcome) ||
        sp.reused !== (sp.outcome !== "pass") || sp.skipped !== 0 || !sp.actionId) return false;
    const pin = await prepare(input);
    if (pin.tree !== sp.gitTree) return false;
    const pair = await readPair(sp.key);
    if (!pair || pair.schema !== 1 || pair.suite !== SUITE || pair.runId !== input.runId || pair.stage !== input.stage ||
        pair.actionId !== sp.actionId || pair.head !== pin.head || pair.base !== input.base || pair.tree !== pin.tree ||
        !Array.isArray(pair.legs) || pair.legs.length !== 2 || pair.legs.some((leg, i) => leg.shard !== SHARDS[i])) return false;
    const rows = await Promise.all(pair.legs.map((leg) => newRows(0, leg.actionId)));
    const reads = await Promise.all(pair.legs.map((leg, i) => readBack(pin, SHARDS[i], { key: leg.key, actionId: leg.actionId, outcome: leg.outcome }, rows[i])));
    if (reads.some((r) => r.errors.length > 0 || !r.leg)) return false;
    const legs = reads.map((r) => r.leg as LegEvidence);
    if (!same(pair.legs, legs.map(toPairLeg)) || crossCheck(legs[0], legs[1]).length > 0) return false;
    return same(fields(reference(sp.key, pin.tree, sp.actionId, input, pair.legs)), fields(sp));
  })().catch(() => false);
}

export function runSuiteProof(input: SuiteProofInput): Promise<Capture> {
  if (process.env.SUITE_RECEIPT_DEADLINE_OFF === "1") console.error("suite-receipt: deadline and idle guards OFF (SUITE_RECEIPT_DEADLINE_OFF)");
  return proofRun(input);
}

async function proofRun(input: SuiteProofInput): Promise<Capture> {
  const limit = suiteBudgetMs(input.timeoutMs);
  // One clock, started before any setup. Locks, both launches, both cleanups, both readbacks and the pair write all count.
  const start = process.hrtime.bigint();
  const elapsed = (): number => Number(process.hrtime.bigint() - start) / 1_000_000;
  const fail = (reason: string, timedOut = false): Capture => {
    const elapsedMs = elapsed();
    timedOut ||= elapsedMs >= limit;
    const detail = timedOut ? suiteOverrun(elapsedMs, limit) : "workflow suite: " + reason;
    return { code: -1, detail, tail: detail, timedOut, elapsedMs };
  };
  let phase = "cannot pin the checkout and installed tools";
  try {
    const pin = await prepare(input);
    phase = "cannot persist the bindings or read the receipt log";
    const launches: Launch[] = [];
    for (const shard of SHARDS) {
      const text = bindingText(pin, shard);
      const bindingSha256 = sha256(text);
      const bindingFile = await writeBinding(text, bindingSha256, pin.cwd);
      launches.push({ shard, actionId: crypto.randomUUID(), bindingSha256, bindingFile });
    }
    const offset = await logSize();
    phase = "cannot launch the receipt wrappers";
    const remaining = limit - elapsed();
    if (remaining < 1) return fail("timeout", true);
    // Both wrappers start together with the same remaining time. Both settle before either is judged.
    const ran = await Promise.all(launches.map((leg) => runWrapper("python3", wrapperArgs(pin, leg.shard), pin.cwd, legEnv(leg), Math.floor(remaining))));
    phase = "receipt or log unreadable";
    const rows = await Promise.all(launches.map((leg) => newRows(offset, leg.actionId)));
    const runs = ran.map((r, i) => judgeRun(pin, r, rows[i]));
    const failures: string[] = [];
    const passed: Array<{ key: string; outcome: string }> = [];
    runs.forEach((r, i) => {
      if (r.ok) passed.push({ key: r.key, outcome: r.outcome });
      else failures.push("change shard " + SHARDS[i] + ": " + r.reason);
    });
    if (failures.length) return fail(failures.join("; "), runs.some((r) => !r.ok && r.timedOut));
    const reads = await Promise.all(launches.map((leg, i) =>
      readBack(pin, leg.shard, { key: passed[i].key, actionId: leg.actionId, outcome: passed[i].outcome }, rows[i])));
    // A fresh run must have the guard setting its environment asks for. A mismatch means the run is not the one that was asked for.
    const envOff = process.env.SUITE_RECEIPT_DEADLINE_OFF === "1";
    const problems = reads.flatMap((r, i) => [...r.errors, ...(r.leg && r.leg.deadlineOff !== envOff ? ["deadline guard differs from the environment"] : [])]
      .map((e) => "change shard " + SHARDS[i] + ": " + e));
    const [a, b] = reads.map((r) => r.leg);
    if (problems.length || !a || !b) return fail(problems.join("; ") || "receipt or log unreadable");
    const pairProblems = crossCheck(a, b);
    if (pairProblems.length) return fail(pairProblems.join("; "));
    // The pair record is stored by its digest. Its own action id is not a log row; the two leg action ids are.
    phase = "cannot persist the pair";
    const pairAction = crypto.randomUUID();
    const record: PairRecord = {
      schema: 1, suite: SUITE, runId: input.runId, stage: input.stage, actionId: pairAction,
      head: pin.head, base: pin.base, tree: pin.tree, legs: [toPairLeg(a), toPairLeg(b)],
    };
    const text = JSON.stringify(record);
    const pairKey = sha256(text);
    await writeBinding(text, pairKey, pin.cwd, "suite-pairs");
    // The write is inside the budget too. A pair written after the deadline is not a pass.
    const elapsedMs = elapsed();
    if (elapsedMs >= limit) return fail("timeout", true);
    const suiteProof = reference(pairKey, pin.tree, pairAction, input, record.legs);
    const tail = VERIFY + " " + suiteProof.outcome + ", zero skips, pair " + pairKey;
    return { code: 0, detail: "", timedOut: false, elapsedMs, tail, suiteProof };
  } catch {
    return fail(phase);
  }
}
