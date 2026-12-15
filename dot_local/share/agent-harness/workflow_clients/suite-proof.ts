// The native host path for the workflow suite's proof: `scripts/ci-suite tests/t3-workflows` on cartwmic/dotfiles.
// The host writes the binding outside the checkout, launches the personal receipt wrapper once, and accepts the run only when
// the wrapper's exit, its final OBL-RESULT, its private receipt and its new log row all agree with what the host sent.
// No shell, no fallback, no retry. This is transport provenance only: a pass is not independent review, quorum or approval.
import { execFile } from "node:child_process";
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const REPO = "cartwmic/dotfiles";
const SUITE = "tests/t3-workflows";
const VERIFY = "scripts/ci-suite tests/t3-workflows";
const ARGV = ["kgate", "--cpu", "4", "--", "scripts/ci-suite", "tests/t3-workflows"];
const INNER = ARGV.slice(4);
const WATCHES = ["scripts/ci-par.py", "scripts/ci-suite", "tests/t3-workflows"];
const PASSING = ["pass", "hit", "hit-after-wait"];
const RESULT_KEYS = "exit,key,ok,outcome,reasons,suite,tree";
const COMMIT = /^[0-9a-f]{40}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const POD = /^kgate-[0-9]+-[0-9]+$/;
export function suiteBudgetMs(timeoutMs: number): number {
  return Math.min(timeoutMs, 120_000);
}

export function suiteOverrun(elapsedMs: number, budgetMs: number): string {
  return `Trust Fast CI owns ${SUITE}. It took ${elapsedMs} ms and missed the ${budgetMs} ms budget set by suiteBudgetMs.`;
}

// Keep unrelated checks (including individual modules) on their own path. Never retry a suite variant via sh.
export function suiteRoute(repo: string, command: string): "native" | "refuse" | "shell" {
  if (repo === REPO && command === VERIFY) return "native";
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

// Only successful, checked receipts get a reference. The action links this use to its journal entry.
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

interface Want {
  key: string;
  tree: string;
  bindingSha: string;
  head: string;
  cwd: string;
  wrapperSha: string;
  helperSha: string;
  runnerSha: string;
  kgateSha: string;
}

interface Ran {
  code: number | null;
  timedOut: boolean;
  stdout: string;
}

const sha256 = (data: string | Buffer): string => crypto.createHash("sha256").update(data).digest("hex");
const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const obj = (v: unknown): Record<string, unknown> => (isObject(v) ? v : {});
const same = (a: unknown, b: unknown): boolean => JSON.stringify(a) === JSON.stringify(b);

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

function logFile(): string {
  return path.join(stateHome(), "agent-ops", "suite-receipts.jsonl");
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

/** The binding bytes, named by their digest, in the host's private state folder and never in the checkout. A file already there must hash to its name. */
async function writeBinding(text: string, digest: string, workReal: string): Promise<string> {
  const dir = path.join(stateHome(), "agent-ops", "suite-bindings");
  if (!path.isAbsolute(dir) || inside(workReal, dir)) throw new Error("invalid binding location");
  await fs.promises.mkdir(dir, { recursive: true, mode: 0o700 });
  const dirReal = await fs.promises.realpath(dir);
  if (inside(workReal, dirReal)) throw new Error("the binding folder is inside the checkout");
  const file = path.join(dirReal, `${digest}.json`);
  try {
    await fs.promises.writeFile(file, text, { mode: 0o600, flag: "wx" });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
    if ((await fs.promises.realpath(file)) !== file || sha256(await fs.promises.readFile(file)) !== digest) throw new Error("the binding file does not hash to its name");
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

async function newRows(offset: number, actionId: string): Promise<Array<Record<string, unknown>>> {
  const file = await fs.promises.open(logFile(), "r");
  try {
    const length = (await file.stat()).size - offset;
    if (length <= 0) return [];
    const data = Buffer.alloc(length);
    const { bytesRead } = await file.read(data, 0, length, offset);
    if (bytesRead !== length || data[length - 1] !== 10) return [];
    return data.toString("utf8", 0, length - 1).split("\n").map((line) => obj(JSON.parse(line))).filter((r) => r.run === actionId);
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
    row = dict(base, utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), sub="run",
               thread=os.environ.get("T3CODE_THREAD_ID") or None, job=os.environ.get("RUN_AND_WAKE_JOB") or None,
               seconds=round(time.monotonic() - started, 3), key=key)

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

/** The wrapper, launched once. Its stdin is closed at once; nothing else is passed in. */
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

/** Why the private receipt does not prove this run: its identity, its inputs, the worker evidence and the zero skips. */
function receiptReasons(top: Record<string, unknown>, w: Want): string[] {
  const o = obj(top.obl);
  const inputs = obj(o.inputs);
  const watch = obj(inputs.watch);
  const run = obj(o.receipt);
  const bad: string[] = [];
  const need = (ok: boolean, why: string): void => {
    if (!ok) bad.push(why);
  };
  need(top.ok === true && top.key === w.key && top.suite === SUITE && top.tree === w.tree && top.rel_cwd === "." && same(top.argv, ARGV), "receipt-identity");
  need(
    inputs.suite === SUITE && inputs.binding === w.bindingSha && inputs.head === w.head && inputs.tree === w.tree && inputs.parser === "unittest" && inputs.cwd === w.cwd &&
      inputs.rel_cwd === "." && same(inputs.argv, ARGV) && inputs.runner === w.runnerSha && inputs.wrapper === w.wrapperSha && inputs.helper === w.helperSha && inputs.kgate === w.kgateSha,
    "receipt-inputs",
  );
  need(same(Object.keys(watch).sort(), WATCHES) && Object.values(watch).every((v) => typeof v === "string" && DIGEST.test(v)) && same(run.watched_before, watch) && same(run.watched_after, watch), "receipt-watches");
  need(typeof o.pod === "string" && POD.test(o.pod) && typeof o.node === "string" && o.node !== "", "receipt-pod");
  need(
    run.ok === true && same(run.reasons, []) && run.exit === 0 && run.skip_parser === "unittest" && run.skips === 0 && run.home_removed === true &&
      same(run.cmd, INNER) && same(run.env_names, []) && run.hostname === o.pod,
    "receipt-run",
  );
  return bad;
}

/** The log row this call wrote, matched by its action id. */
function rowMatches(row: Record<string, unknown>, w: Want, outcome: string): boolean {
  return row.sub === "run" && row.rel_cwd === "." && row.suite === SUITE && row.key === w.key && row.tree === w.tree && row.outcome === outcome && row.exit === 0 &&
    row.obligation === true && same(row.reasons, []);
}

// The installed distribution supplies the tools. No component is loaded from the checkout being checked.
async function prepare(input: SuiteProofInput) {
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
  const [wrapperSha, kgateSha, runnerSha, helperSha] = await Promise.all([tools.wrapper, tools.kgate, tools.runner, tools.helper].map(async (file) => {
    const source = await fs.promises.realpath(file);
    if (inside(work, source)) throw new Error("tool in consumer checkout");
    return sha256(await fs.promises.readFile(source));
  }));
  const text = JSON.stringify({
    schema: 1, suite: SUITE, argv: ARGV, head, base: input.base,
    author: "git-author:sha256:" + sha256(head + "\n" + who.out.trim()),
    producer: "proof_run.py:sha256:" + runnerSha,
    coverage: [SUITE], watches: WATCHES, env: {},
    runner_sha256: runnerSha, wrapper_sha256: wrapperSha, helper_sha256: helperSha, kgate_sha256: kgateSha,
  });
  const want = { tree, bindingSha: sha256(text), head, cwd: work, wrapperSha, helperSha, runnerSha, kgateSha };
  return { tools, text, want };
}

async function readReceipt(want: Want) {
  const raw = await fs.promises.readFile(path.join(stateHome(), "agent-ops", "suite-receipts", want.key + ".json"));
  const rec = obj(JSON.parse(raw.toString("utf8")));
  const errors = receiptReasons(rec, want);
  const o = obj(rec.obl);
  return { errors, receiptSha256: sha256(raw), pod: String(o.pod), node: String(o.node) };
}

// Verification may resume after a long check-in. Rebuild the binding and read the proof again without launching a job.
export function checkSuiteProof(input: SuiteProofInput, sp: SuiteReference): Promise<boolean> {
  return (async () => {
    if (!DIGEST.test(sp.key) || sp.runId !== input.runId || sp.stage !== input.stage || !PASSING.includes(sp.outcome) ||
        sp.reused !== (sp.outcome !== "pass") || sp.skipped !== 0 || !sp.actionId) return false;
    const { want } = await prepare(input);
    if (want.tree !== sp.gitTree || want.bindingSha !== sp.bindingSha256) return false;
    const binding = path.join(stateHome(), "agent-ops", "suite-bindings", want.bindingSha + ".json");
    if (sha256(await fs.promises.readFile(binding)) !== want.bindingSha) return false;
    const rec = await readReceipt({ ...want, key: sp.key });
    return !rec.errors.length && rec.receiptSha256 === sp.receiptSha256 && rec.pod === sp.pod && rec.node === sp.node;
  })().catch(() => false);
}

export function runSuiteProof(input: SuiteProofInput): Promise<Capture> {
  return proofRun(input);
}

async function proofRun(input: SuiteProofInput): Promise<Capture> {
  const limit = suiteBudgetMs(input.timeoutMs);
  let start: bigint | undefined;
  const duration = () => start === undefined ? 0 : Number(process.hrtime.bigint() - start) / 1_000_000;
  const fail = (reason: string, timedOut = false): Capture => {
    const elapsedMs = duration();
    timedOut ||= elapsedMs >= limit;
    const detail = timedOut ? suiteOverrun(elapsedMs, limit) : "workflow suite: " + reason;
    return { code: -1, detail, tail: detail, timedOut, elapsedMs };
  };
  let phase = "cannot pin the checkout and installed tools";
  try {
    const { tools, text, want } = await prepare(input);
    phase = "cannot persist the binding or read the receipt log";
    const binding = await writeBinding(text, want.bindingSha, want.cwd);
    const actionId = crypto.randomUUID();
    const offset = await logSize();
    const env = {
      ...process.env, SUITE_RECEIPT_SKIP_PARSER: "unittest",
      SUITE_RECEIPT_OBL_INPUT: binding, SUITE_RECEIPT_RUN: actionId,
    };
    phase = "cannot launch the receipt wrapper";
    // Include lock contention, worker startup, cleanup, cache hits and final evidence checks.
    start = process.hrtime.bigint();
    const args = ["-I", "-c", PINNED_WRAPPER, want.wrapperSha, tools.wrapper, want.helperSha, "--suite", SUITE, "--", ...ARGV];
    const ran = await runWrapper("python3", args, want.cwd, env, limit);
    if (ran.timedOut) return fail("timeout", true);
    if (ran.code === null) return fail("wrapper did not complete");
    const parsed = parseResult(ran.stdout);
    if (ran.code !== 0) {
      if (!parsed.ok) return fail("receipt execution failure, " + parsed.reason);
      const v = parsed.value;
      const failedRun = v.outcome === "fail" || v.outcome === "interrupted";
      const expected = ran.code === 64 ? "refused" : ran.code === 2 ? "bad-input" : ran.code === 3 ? "execution-failure" : null;
      if ((!failedRun && (!expected || v.outcome !== expected)) || v.ok !== false || v.exit !== ran.code ||
          v.suite !== SUITE || !Array.isArray(v.reasons) || !v.reasons.length || (!failedRun && v.reasons.length !== 1) ||
          !v.reasons.every((reason) => typeof reason === "string")) return fail("inconsistent receipt failure result");
      phase = "receipt execution failure, cannot read failure log";
      const rows = await newRows(offset, actionId);
      const row = rows[0];
      if (rows.length !== 1 || row.obligation !== true || row.outcome !== v.outcome || row.exit !== ran.code ||
          row.suite !== SUITE || !same(row.reasons, v.reasons) ||
          (failedRun && (v.tree !== want.tree || row.tree !== want.tree || typeof v.key !== "string" ||
            !DIGEST.test(v.key) || row.key !== v.key))) return fail("receipt execution failure, missing or inconsistent log");
      return fail(v.outcome + " (wrapper exit " + ran.code + "): " + v.reasons.join(", "));
    }
    if (!parsed.ok) return fail(parsed.reason);
    const result = parsed.value;
    const bad = resultReasons(result);
    if (bad.length) return fail(bad.join(", "));
    if (result.tree !== want.tree) return fail("worker tree differs from reviewed tree");
    const key = String(result.key);
    const outcome = String(result.outcome);
    const pinned = { ...want, key };
    phase = "receipt or log unreadable";
    const [rec, rows] = await Promise.all([readReceipt(pinned), newRows(offset, actionId)]);
    if (rec.errors.length) return fail(rec.errors.join(", "));
    if (rows.length !== 1 || !rowMatches(rows[0], pinned, outcome)) return fail("no unique matching action log");
    const suiteProof = {
      key, bindingSha256: want.bindingSha, gitTree: want.tree, receiptSha256: rec.receiptSha256,
      outcome, reused: outcome !== "pass", skipped: 0, pod: rec.pod, node: rec.node,
      actionId, runId: input.runId, stage: input.stage,
    };
    const elapsedMs = duration();
    if (elapsedMs >= limit) return fail("timeout", true);
    const tail = VERIFY + " " + outcome + ", zero skips, receipt " + key;
    return { code: 0, detail: "", timedOut: false, elapsedMs, tail, suiteProof };
  } catch {
    return fail(phase);
  }
}
