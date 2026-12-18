// GitHub PR check classification, cartwmic/dotfiles same-run budget verification, check polling, and fresh PR/check reads.
// Personal profile only. Uses only `export function` and `export type` so tests/t3-workflows/ts_loader.js loads it directly.
import * as timers from "node:timers/promises";

export type CheckRunner = (bin: string, args: string[], opts: { timeout: number }) => Promise<{ code: number | null; stdout: string; stderr: string }>;
export type BudgetVerdict = { state: "ok" | "pending" | "refuse"; kind: string; runId: string | null; detail: string };
export type WorkflowJobExpectation =
  | { ok: true; fullJobs: string[]; prOnlyJobs: string[] }
  | { ok: false; reason: string };
export type FullRunEvidence = {
  run: Record<string, unknown>;
  jobs: Array<Record<string, unknown>>;
  jobsTotalCount?: number;
  jobsPages?: Array<Record<string, unknown>>;
};
export type StandingChecksResult = {
  ok: boolean;
  detail: string;
  ciIdentity?: {
    head: string;
    ciRunId: string | null;
    ciRunAttempt: number | null;
    workflowId: number | null;
    workflowPath: string | null;
    event: string | null;
    expectedFullJobs: string[];
    fullRunJobIds: number[];
    checkRunIds: number[];
    statusContexts: string[];
    totalChecks: number;
  };
};

const TARGET_BRANCH = "main";
const BUDGET_REPO = "cartwmic/dotfiles";
/** Advisory checks reported for visibility that must never block merges (neither in branch protection nor in the merge gate). */
const ADVISORY_CHECKS = new Set(["ci-time-budget", "reached-lines"]);
/** On the budget repo (AGENT-323) the PR timer is `fast-time-budget`, advisory; `ci-time-budget` there is the required full-suite check. */
const BUDGET_REPO_ADVISORY_CHECKS = new Set(["fast-time-budget", "reached-lines"]);
/** The budget repo's own names: the full suite's `tests` and `ci-time-budget`. They never count as ordinary checks there; requiredBudget reads them. */
const RESERVED_CHECKS = new Set(["ci-time-budget", "tests"]);
const RUN_URL = /^https:\/\/github\.com\/cartwmic\/dotfiles\/actions\/runs\/(\d+)\/job\/\d+/i;
const RUN_JOB_URL = /^https:\/\/github\.com\/cartwmic\/dotfiles\/actions\/runs\/(\d+)\/job\/(\d+)(?:[/?#].*)?$/i;
const HEX_HEAD = /^[0-9a-f]+$/;
const BUDGET_REMEDY = "gh run list -w ci.yml -e workflow_dispatch -c <sha>. Active? gh run watch <id> --exit-status --interval 60. Old head? git fetch origin && git merge origin/main && git push. Undispatched: gh workflow run ci.yml --ref <branch> once. Dispatched? Fix, new SHA, no repeat.";
/** The refusal and wait texts for the budget repo. `<run-id>` is replaced only with a run id the reader parsed from a detailsUrl. Byte-identical to pr_plane_key.py. */
const BUDGET_TEXT = {
  missing: `No full CI. ${BUDGET_REMEDY}`,
  ambiguous: `Ambiguous. ${BUDGET_REMEDY}`,
  "budget-absent": `No budget. ${BUDGET_REMEDY}`,
  running: "full CI is still running (run <run-id>). Do not dispatch again. gh run watch <run-id> --exit-status --interval 60, then retry the merge.",
  queued: "full CI is queued. Do not dispatch again. gh run list -w ci.yml -e workflow_dispatch -c <sha>, then gh run watch <id> --exit-status --interval 60, then retry the merge.",
  failed: "full CI failed in run <run-id>; never dispatch on this head again. Why: gh run view <run-id> --log-failed. Fix (overrun = speed defect), commit, git fetch origin && git merge origin/main && git push, then gh workflow run ci.yml --ref <branch> once.",
  "failed-no-run": "full CI failed; never dispatch on this head again. Find the run: gh run list -w ci.yml -e workflow_dispatch -c <sha>. Why: gh run view <id> --log-failed. Fix, commit, git fetch origin && git merge origin/main && git push, then gh workflow run ci.yml --ref <branch> once.",
};

const isRecord = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const isBudgetRepo = (repo?: string): boolean => (repo ?? "").toLowerCase() === BUDGET_REPO;
const upper = (v: unknown): string => String(v ?? "").toUpperCase();
const checkName = (c: unknown): string => String(((c ?? {}) as Record<string, unknown>).context ?? ((c ?? {}) as Record<string, unknown>).name ?? "");
const isStatusContext = (c: Record<string, unknown>): boolean => "state" in c || "context" in c || c.__typename === "StatusContext";
const isReservedEntry = (c: unknown): c is Record<string, unknown> => !!c && typeof c === "object" && RESERVED_CHECKS.has(checkName(c));
const textFor = (key: keyof typeof BUDGET_TEXT, runId?: string): string => BUDGET_TEXT[key].split("<run-id>").join(runId ?? "");
const verdict = (state: BudgetVerdict["state"], kind: string, runId: string | null, detail: string): BudgetVerdict => ({ state, kind, runId, detail });
const ambiguousBudget = (): BudgetVerdict => verdict("refuse", "ambiguous", null, textFor("ambiguous"));
const isTrackedCheck = (c: unknown, repo?: string): boolean => !isGateCheck(c) && !isAdvisoryCheck(c, repo);
const ordinaryChecks = (rollup: unknown[], repo?: string): unknown[] => rollup.filter((c) => isTrackedCheck(c, repo) && !(isBudgetRepo(repo) && isReservedEntry(c)));
const runIdOf = (c: Record<string, unknown>): string | null => RUN_URL.exec(String(c.detailsUrl ?? ""))?.[1] ?? null;

function parseRunJobUrl(url: unknown): { runId: number; jobId: number } | null {
  if (typeof url !== "string") return null;
  const m = RUN_JOB_URL.exec(url);
  if (!m) return null;
  const runId = Number(m[1]);
  const jobId = Number(m[2]);
  if (!Number.isSafeInteger(runId) || runId <= 0 || !Number.isSafeInteger(jobId) || jobId <= 0) return null;
  return { runId, jobId };
}

function isSkippedFullJobExpression(name: string, expectedSet: ReadonlySet<string>): boolean {
  if (expectedSet.has(name)) return true;
  if (!name.startsWith("github.event_name == 'pull_request'")) return false;
  const wrapped = "${{" + name + "}}";
  const single = resolveJobDisplayName("_", wrapped, "workflow_dispatch", null);
  if (single && expectedSet.has(single)) return true;
  const s1 = resolveJobDisplayName("_", wrapped, "workflow_dispatch", { key: "shard", val: 1 });
  const s2 = resolveJobDisplayName("_", wrapped, "workflow_dispatch", { key: "shard", val: 2 });
  return Boolean((s1 && expectedSet.has(s1)) || (s2 && expectedSet.has(s2)));
}

function repoOf(prUrl: string): string {
  const pr = parsePr(prUrl);
  return pr ? `${pr.owner}/${pr.repo}`.toLowerCase() : "";
}

function envMs(name: string, fallback: number): number {
  const n = Number(process.env[name]);
  return process.env[name] !== undefined && Number.isFinite(n) && n >= 0 ? n : fallback;
}

function isPending(c: Record<string, unknown>): boolean {
  if ("state" in c && c.state !== undefined) return ["PENDING", "EXPECTED"].includes(upper(c.state));
  return upper(c.status) !== "COMPLETED";
}

async function ghJson(run: CheckRunner, args: string[]): Promise<{ ok: true; data: unknown } | { ok: false; err: string }> {
  const res = await run("gh", args, { timeout: 30_000 });
  if (res.code !== 0) return { ok: false, err: `gh ${args[0]} ${args[1]} failed` };
  try {
    return { ok: true, data: JSON.parse(res.stdout) };
  } catch (err) {
    return { ok: false, err: String(err).slice(0, 200) };
  }
}

/** Parses owner, repo, and number from a GitHub pull request URL. */
export function parsePr(url: string): { owner: string; repo: string; number: string } | null {
  const m = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)\/pull\/(\d+)/.exec(url);
  return m ? { owner: m[1], repo: m[2], number: m[3] } : null;
}

/** Checks that a PR targets main; returns an execution-failure or wrong-target problem otherwise. */
export function targetProblem(branch: unknown): { kind: "execution-failure" | "wrong-target"; detail: string } | null {
  if (typeof branch !== "string" || !branch.trim()) return { kind: "execution-failure", detail: "PR target unreadable" };
  if (branch !== TARGET_BRANCH) return { kind: "wrong-target", detail: `The gate handles main only. This PR targets ${branch}.` };
  return null;
}

/** A check that the gate itself posted: its own status must never count for or against it. */
export function isGateCheck(c: unknown): boolean {
  return checkName(c).startsWith("merge-gate/");
}

/** Advisory checks reported for visibility that must never block merges. */
export function isAdvisoryCheck(c: unknown, repo?: string): boolean {
  return (isBudgetRepo(repo) ? BUDGET_REPO_ADVISORY_CHECKS : ADVISORY_CHECKS).has(checkName(c));
}

/** The budget repo's same-run pair (AGENT-323): exactly one successful `tests` and one successful `ci-time-budget` CheckRun, from the same Actions run. The first matching cause wins. Pure; the readers only read the rollup. */
export function requiredBudget(rollup: unknown): BudgetVerdict {
  const reserved = (Array.isArray(rollup) ? rollup : []).filter(isReservedEntry);
  const missing = () => verdict("refuse", "missing", null, textFor("missing"));
  const failed = (run: string) => verdict("refuse", "failed", run, textFor("failed", run));
  if (reserved.some(isStatusContext)) return ambiguousBudget();
  const open = reserved.find((c) => upper(c.status) !== "COMPLETED");
  if (open) {
    const run = runIdOf(open);
    return run ? verdict("pending", "running", run, textFor("running", run)) : verdict("pending", "queued", null, textFor("queued"));
  }
  const budgets = reserved.filter((c) => checkName(c) === "ci-time-budget");
  const tests = reserved.filter((c) => checkName(c) === "tests");
  if (budgets.length > 1 || tests.length > 1) return ambiguousBudget();
  if (budgets.length === 0) {
    if (tests.length === 0) return missing();
    const only = tests[0];
    if (upper(only.conclusion) === "SUCCESS") return verdict("pending", "budget-absent", runIdOf(only), textFor("budget-absent"));
    if (upper(only.conclusion) === "SKIPPED") return missing();
    const run = runIdOf(only);
    return run ? failed(run) : verdict("refuse", "failed-no-run", null, textFor("failed-no-run"));
  }
  const budget = budgets[0];
  const budgetRun = runIdOf(budget);
  if (!budgetRun) return ambiguousBudget();
  if (tests.length === 0) return missing();
  const testsRun = runIdOf(tests[0]);
  if (!testsRun || testsRun !== budgetRun) return ambiguousBudget();
  for (const c of [tests[0], budget]) {
    if (upper(c.conclusion) === "SKIPPED") return missing();
    if (upper(c.conclusion) !== "SUCCESS") return failed(budgetRun);
  }
  return verdict("ok", "ok", budgetRun, `full CI passed in run ${budgetRun}`);
}

/** AGENT-323, dotfiles only: the same-run pair from the PR head's own full check list (every page of `gh api --paginate --slurp .../commits/<head>/check-runs?filter=all&per_page=100`). The summary keeps its reserved StatusContexts only, so no result counts twice. A bad head, page, run or field refuses as ambiguous. Pure; the rows then go through requiredBudget unchanged. */
export function budgetFromChecks(rollup: unknown, pages: unknown, head: string): BudgetVerdict {
  if (!HEX_HEAD.test(head) || !Array.isArray(pages) || pages.length === 0) return ambiguousBudget();
  const runs: unknown[] = [];
  let total: number | null = null;
  for (const page of pages) {
    if (!isRecord(page)) return ambiguousBudget();
    const count = page.total_count;
    if (typeof count !== "number" || !Number.isInteger(count) || count < 0) return ambiguousBudget();
    if (total === null) total = count;
    else if (count !== total) return ambiguousBudget();
    if (!Array.isArray(page.check_runs)) return ambiguousBudget();
    for (const run of page.check_runs) runs.push(run);
  }
  if (runs.length !== total) return ambiguousBudget();
  const mapped: Record<string, unknown>[] = [];
  for (const run of runs) {
    if (!isRecord(run) || typeof run.name !== "string" || run.head_sha !== head) return ambiguousBudget();
    if (!RESERVED_CHECKS.has(run.name)) continue;
    const { status, conclusion, details_url: url } = run;
    if (typeof status !== "string" || (conclusion != null && typeof conclusion !== "string") || (url != null && typeof url !== "string")) return ambiguousBudget();
    mapped.push({ name: run.name, status: status.toUpperCase(), conclusion: String(conclusion ?? "").toUpperCase(), detailsUrl: String(url ?? "") });
  }
  const summary = Array.isArray(rollup) ? rollup.filter((c) => isReservedEntry(c) && isStatusContext(c)) : [];
  return requiredBudget([...mapped, ...summary]);
}

/** AGENT-323: reads the head's check list (every page) and returns its same-run pair. "unreadable" when gh fails or answers no JSON. A head that is not hex never reaches gh, and nothing falls back to the summary or another head. */
async function headBudget(run: CheckRunner, head: string, rollup: unknown): Promise<BudgetVerdict | "unreadable"> {
  if (!HEX_HEAD.test(head)) return ambiguousBudget();
  const got = await ghJson(run, ["api", "--paginate", "--slurp", `repos/${BUDGET_REPO}/commits/${head}/check-runs?filter=all&per_page=100`]);
  return got.ok ? budgetFromChecks(rollup, got.data, head) : "unreadable";
}

/** True when any non-advisory check other than the gate's own is still running; on the budget repo, also while its same-run pair is pending. */
export function checksPending(rollup: unknown, repo?: string, budget?: BudgetVerdict): boolean {
  if (!Array.isArray(rollup)) return false;
  const ordinaryPending = ordinaryChecks(rollup, repo).some((c) => !c || typeof c !== "object" || isPending(c as Record<string, unknown>));
  return ordinaryPending || (isBudgetRepo(repo) && (budget ?? requiredBudget(rollup)).state === "pending");
}

/** Fails closed: an unreadable rollup, or one with no check but the gate's own or advisory checks, is not clean. A repo with no CI cannot pass the gate by having nothing to run. On the budget repo the same-run pair is checked first, then the ordinary checks. */
export function checksAreClean(rollup: unknown, repo?: string, budget?: BudgetVerdict): { ok: boolean; detail: string } {
  if (!Array.isArray(rollup)) return { ok: false, detail: "check list unreadable" };
  if (rollup.length === 0) return { ok: false, detail: "no-checks" };
  if (isBudgetRepo(repo)) {
    const pair = budget ?? requiredBudget(rollup);
    if (pair.state !== "ok") return { ok: false, detail: pair.detail };
  }
  const others = ordinaryChecks(rollup, repo);
  if (others.length === 0) return { ok: false, detail: "no-checks" };
  const bad = others.filter((c) => {
    if (!c || typeof c !== "object") return true;
    const x = c as Record<string, unknown>;
    if ("state" in x && x.state !== undefined) return upper(x.state) !== "SUCCESS";
    if (upper(x.status) !== "COMPLETED") return true;
    return !["SUCCESS", "SKIPPED", "NEUTRAL"].includes(upper(x.conclusion));
  });
  return bad.length > 0 ? { ok: false, detail: `${bad.length} failing/pending check(s)` } : { ok: true, detail: `${others.length} check(s) passed` };
}

/** Waits for every check except the gate's own to finish. Returns only `{ state, detail }` and keeps no head or verdict cache across calls. */
export function waitForChecks(run: CheckRunner, prUrl: string): Promise<{ state: "ready" | "closed" | "timeout" | "error" | "no-checks" | "wrong-target"; detail: string }> {
  return (async () => {
    const poll = envMs("MERGE_GATE_POLL_MS", 30_000);
    const settle = envMs("MERGE_GATE_SETTLE_MS", 60_000);
    const max = envMs("MERGE_GATE_WAIT_MS", 30 * 60_000);
    const t0 = Date.now();
    const repo = repoOf(prUrl);
    const fields = isBudgetRepo(repo) ? "state,statusCheckRollup,baseRefName,headRefOid" : "state,statusCheckRollup,baseRefName";
    let lastPending = "";
    let failures = 0;
    for (;;) {
      const got = await ghJson(run, ["pr", "view", prUrl, "--json", fields]);
      const parsed = got.ok ? (got.data as Record<string, unknown> | null) : null;
      const badRollup = !parsed || (parsed.state === "OPEN" && !Array.isArray(parsed.statusCheckRollup));
      // On the budget repo the same-run pair is read from the head's own check list (AGENT-323). Unreadable resets only when both reads succeed.
      const budget = !badRollup && parsed!.state === "OPEN" && isBudgetRepo(repo)
        ? await headBudget(run, String(parsed!.headRefOid ?? ""), parsed!.statusCheckRollup)
        : null;
      if (badRollup || budget === "unreadable") {
        if (++failures >= 3) return { state: "error", detail: !parsed ? "gh pr view failed 3 times" : "check list unreadable 3 times" };
      } else {
        failures = 0;
        if (parsed!.state !== "OPEN") return { state: "closed", detail: `state=${parsed!.state}` };
        const target = targetProblem(parsed!.baseRefName);
        if (target) return { state: target.kind === "wrong-target" ? "wrong-target" : "error", detail: target.detail };
        const rollup = parsed!.statusCheckRollup as unknown[];
        // Keep reserved checks in `others` here so a budget-pair-only PR advances to readPrChecks (`pr-not-ready`: `no-checks`) rather than blocking early as `no-checks`.
        const others = rollup.filter((c) => isTrackedCheck(c, repo));
        const settling = others.length === 0 && Date.now() - t0 < settle;
        if (others.length === 0 && !settling) return { state: "no-checks", detail: "no-checks" };
        if (!checksPending(rollup, repo, budget ?? undefined) && !settling) return { state: "ready", detail: `${others.length} check(s)` };
        lastPending = budget && budget.state === "pending" ? budget.detail : "";
      }
      if (Date.now() - t0 >= max) return { state: "timeout", detail: lastPending || "checks did not finish" };
      await timers.setTimeout(poll);
    }
  })();
}

/** Performs a fresh, standalone GitHub PR and exact-head check verification independent of polling. */
export function readPrChecks(run: CheckRunner, prUrl: string): Promise<{ ok: boolean; detail: string; head: string; body: string }> {
  return (async () => {
    const fail = (detail: string) => ({ ok: false, detail, head: "", body: "" });
    const got = await ghJson(run, ["pr", "view", prUrl, "--json", "mergeable,state,statusCheckRollup,headRefOid,baseRefName,body"]);
    if (!got.ok) return fail(got.err);
    try {
      const parsed = got.data as Record<string, unknown>;
      const head = String(parsed.headRefOid ?? "");
      const body = String(parsed.body ?? "");
      if (parsed.state !== "OPEN") return fail(`state=${parsed.state}`);
      const target = targetProblem(parsed.baseRefName);
      if (target) return fail(target.detail);
      if (parsed.mergeable !== "MERGEABLE") return fail(`mergeable=${parsed.mergeable}`);
      const repo = repoOf(prUrl);
      let budget: BudgetVerdict | undefined;
      if (isBudgetRepo(repo)) {
        const headVerdict = await headBudget(run, head, parsed.statusCheckRollup);
        budget = headVerdict === "unreadable" ? ambiguousBudget() : headVerdict;
      }
      const chk = checksAreClean(parsed.statusCheckRollup, repo, budget);
      return chk.ok ? { ok: true, detail: `mergeable; ${chk.detail}`, head, body } : fail(chk.detail);
    } catch (err) {
      return fail(String(err).slice(0, 200));
    }
  })();
}

function unquoteYamlScalar(raw: string): string {
  const s = raw.trim();
  if ((s.startsWith("'") && s.endsWith("'")) || (s.startsWith('"') && s.endsWith('"'))) {
    return s.slice(1, -1);
  }
  return s;
}

function stripYamlComment(line: string): string {
  let inSingle = false;
  let inDouble = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === "'" && !inDouble) inSingle = !inSingle;
    else if (ch === '"' && !inSingle && line[i - 1] !== "\\") inDouble = !inDouble;
    else if (ch === "#" && !inSingle && !inDouble && (i === 0 || /\s/.test(line[i - 1]))) {
      return line.slice(0, i);
    }
  }
  return line;
}

function stripExprWrapper(raw: string): string {
  const t = raw.trim();
  if (t.startsWith("${{") && t.endsWith("}}")) return t.slice(3, -2).trim();
  return t;
}

function evalWorkflowIf(rawIf: string | undefined): "full" | "pr-only" | "unsupported" {
  if (rawIf === undefined) return "full";
  const expr = stripExprWrapper(rawIf).replace(/\s+/g, " ");
  if (expr === "github.event_name == 'pull_request'") return "pr-only";
  if (expr === "github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main')") {
    return "pr-only";
  }
  if (
    expr === "github.event_name != 'pull_request'" ||
    expr === "!cancelled() && github.event_name != 'pull_request' && needs.plan.outputs.run == ''" ||
    expr === "github.event_name != 'pull_request' && !cancelled() && needs.plan.outputs.run == ''" ||
    /^!cancelled\(\) && \(needs\.[a-z0-9_-]+\.result == 'success' \|\| needs\.[a-z0-9_-]+\.result == 'failure'(?: \|\| needs\.[a-z0-9_-]+\.result == 'success' \|\| needs\.[a-z0-9_-]+\.result == 'failure')*\)$/.test(expr)
  ) {
    return "full";
  }
  return "unsupported";
}

function resolveJobDisplayName(
  jobId: string,
  rawName: string | undefined,
  eventKind: "pull_request" | "workflow_dispatch",
  matrixVar: { key: string; val: unknown } | null,
): string | null {
  if (rawName === undefined) return jobId;
  const s = unquoteYamlScalar(rawName);
  if (!s.includes("${{")) return s.trim() || null;
  const inner = stripExprWrapper(s);
  const simple = /^github\.event_name\s*==\s*'pull_request'\s*&&\s*'([^']+)'\s*\|\|\s*'([^']+)'$/.exec(inner);
  if (simple) {
    return eventKind === "pull_request" ? simple[1] : simple[2];
  }
  const shardExpr = /^github\.event_name\s*==\s*'pull_request'\s*&&\s*\(matrix\.shard\s*==\s*(\d+)\s*&&\s*'([^']+)'\s*\|\|\s*'([^']+)'\)\s*\|\|\s*\(matrix\.shard\s*==\s*(\d+)\s*&&\s*'([^']+)'\s*\|\|\s*'([^']+)'\)$/.exec(inner);
  if (shardExpr && matrixVar && matrixVar.key === "shard" && typeof matrixVar.val === "number") {
    if (eventKind === "pull_request") {
      return matrixVar.val === Number(shardExpr[1]) ? shardExpr[2] : shardExpr[3];
    }
    return matrixVar.val === Number(shardExpr[4]) ? shardExpr[5] : shardExpr[6];
  }
  return null;
}

/**
 * Derive the expected `workflow_dispatch` full-CI job display names and PR-only skipped job names
 * directly from the trusted base `.github/workflows/ci.yml`. Refuses anchors, unsupported YAML,
 * or unsupported matrix/expression syntax rather than inferring a partial job set.
 */
export function expectedFullJobsFromWorkflowYaml(yamlText: string): WorkflowJobExpectation {
  if (typeof yamlText !== "string" || !yamlText.trim()) {
    return { ok: false, reason: "workflow-yaml-empty" };
  }
  const lines = yamlText.split(/\r?\n/);
  let inJobs = false;
  let jobsIndent = -1;
  type ParsedJob = {
    id: string;
    indent: number;
    name?: string;
    ifExpr?: string;
    matrix?: Record<string, Array<string | number>>;
    inStrategy?: boolean;
    strategyIndent?: number;
    inMatrix?: boolean;
    matrixIndent?: number;
  };
  const jobs: ParsedJob[] = [];
  let current: ParsedJob | null = null;
  let blockScalarIndent = -1;

  for (const rawLine of lines) {
    const clean = stripYamlComment(rawLine);
    if (!clean.trim()) continue;
    const indent = clean.search(/\S/);
    const trimmed = clean.trim();
    if (blockScalarIndent >= 0) {
      if (indent > blockScalarIndent) continue;
      blockScalarIndent = -1;
    }
    if (trimmed === "---") continue;
    if (/(?:^|\s)[&*][A-Za-z0-9_-]+|^<<\s*:/.test(trimmed)) {
      return { ok: false, reason: "unsupported-yaml-anchor-or-alias" };
    }
    if (!inJobs) {
      if (/^jobs\s*:\s*$/.test(trimmed)) {
        inJobs = true;
        jobsIndent = indent;
      }
      continue;
    }
    if (indent <= jobsIndent && !trimmed.startsWith("-")) {
      break;
    }
    if (current === null || indent <= current.indent) {
      const m = /^([A-Za-z0-9_-]+)\s*:\s*$/.exec(trimmed);
      if (!m) return { ok: false, reason: "unsupported-yaml-job-header" };
      current = { id: m[1], indent };
      jobs.push(current);
      continue;
    }
    if (current.inMatrix && indent <= (current.matrixIndent ?? current.indent)) {
      current.inMatrix = false;
    }
    if (current.inStrategy && indent <= (current.strategyIndent ?? current.indent)) {
      current.inStrategy = false;
      current.inMatrix = false;
    }
    if (current.inMatrix) {
      const mm = /^([A-Za-z0-9_-]+)\s*:\s*\[([^\]]*)\]\s*$/.exec(trimmed);
      if (!mm) return { ok: false, reason: "unsupported-matrix-expression" };
      const vals = mm[2].split(",").map((x) => x.trim()).filter(Boolean).map((x) => {
        if (/^-?\d+$/.test(x)) return Number(x);
        const u = unquoteYamlScalar(x);
        if (u.includes("${{")) throw new Error("unsupported-matrix-value");
        return u;
      });
      if (vals.length === 0) return { ok: false, reason: "empty-matrix-values" };
      current.matrix = current.matrix ?? {};
      current.matrix[mm[1]] = vals;
      continue;
    }
    if (current.inStrategy) {
      if (/^matrix\s*:\s*$/.test(trimmed)) {
        current.inMatrix = true;
        current.matrixIndent = indent;
        continue;
      }
      if (/^matrix\s*:/.test(trimmed)) {
        return { ok: false, reason: "unsupported-matrix-expression" };
      }
      continue;
    }
    const kv = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/.exec(trimmed);
    if (!kv) {
      if (trimmed.startsWith("-")) continue;
      return { ok: false, reason: "unsupported-yaml-syntax" };
    }
    const [, key, rest] = kv;
    if (rest === "|" || rest === "|-" || rest === ">" || rest === ">-") {
      blockScalarIndent = indent;
      continue;
    }
    if (indent > current.indent + 4) continue;
    if (key === "name") {
      if (current.name !== undefined) return { ok: false, reason: "duplicate-job-name-key" };
      current.name = rest;
    } else if (key === "if") {
      if (current.ifExpr !== undefined) return { ok: false, reason: "duplicate-job-if-key" };
      current.ifExpr = rest;
    } else if (key === "strategy") {
      current.inStrategy = true;
      current.strategyIndent = indent;
      if (rest.trim() !== "") return { ok: false, reason: "unsupported-strategy-expression" };
    }
  }

  if (!inJobs || jobs.length === 0) return { ok: false, reason: "workflow-yaml-no-jobs" };
  const fullJobs: string[] = [];
  const prOnlyJobs: string[] = [];
  for (const job of jobs) {
    const kind = evalWorkflowIf(job.ifExpr);
    if (kind === "unsupported") return { ok: false, reason: `unsupported-if-expression:${job.id}` };
    const matrixKeys = job.matrix ? Object.keys(job.matrix) : [];
    if (matrixKeys.length > 1) return { ok: false, reason: `unsupported-multi-matrix:${job.id}` };
    if (matrixKeys.length === 1) {
      const mKey = matrixKeys[0];
      for (const val of job.matrix![mKey]) {
        const display = resolveJobDisplayName(job.id, job.name, "workflow_dispatch", { key: mKey, val });
        if (!display) return { ok: false, reason: `unsupported-matrix-name:${job.id}` };
        if (kind === "full") fullJobs.push(display);
        else prOnlyJobs.push(display);
      }
    } else {
      const display = resolveJobDisplayName(job.id, job.name, "workflow_dispatch", null);
      if (!display) return { ok: false, reason: `unsupported-job-name:${job.id}` };
      if (kind === "full") fullJobs.push(display);
      else prOnlyJobs.push(display);
    }
  }
  if (fullJobs.length === 0) return { ok: false, reason: "no-full-jobs" };
  if (new Set(fullJobs).size !== fullJobs.length) return { ok: false, reason: "duplicate-full-job-name" };
  return { ok: true, fullJobs, prOnlyJobs };
}

/**
 * Standing-approval GitHub checks verifier (AGENT-441 v3 + Builder clarification):
 * - Checks all non-advisory, non-`merge-gate/*` StatusContexts in `rollup` (`state === "SUCCESS"`).
 * - Checks all CheckRuns in `pages` (`total_count`, `head_sha === head`, zero pending/failed/neutral/skipped).
 * - On `cartwmic/dotfiles`, additionally verifies single-run / single-attempt full-CI completeness
 *   (trusted repo + `.github/workflows/ci.yml` + `workflow_id` + literal `workflow_dispatch`, every job in
 *   `expectedFullJobs` succeeded once in `(ciRunId, runAttempt)`, keeping PR-only skips separate, and
 *   independent PR-lane `fast` and `guard` CheckRuns on `head`).
 */
export function standingChecksAreClean(
  rollup: unknown,
  pages: unknown,
  head: string,
  repo: string,
  fullRunEvidence?: FullRunEvidence,
  expectedFullJobs?: readonly string[],
  expectedPrOnlyJobs: readonly string[] = [],
  expectedWorkflowId?: number,
): StandingChecksResult {
  const fail = (detail: string): StandingChecksResult => ({ ok: false, detail });
  if (!HEX_HEAD.test(head)) return fail("invalid-head-sha");
  if (!Array.isArray(rollup) || rollup.length === 0) return fail("no-checks");
  if (!Array.isArray(pages) || pages.length === 0) return fail("check-runs-pages-missing");

  const statusContexts: string[] = [];
  for (const item of rollup) {
    if (!isRecord(item)) return fail("malformed-rollup-entry");
    if (!isStatusContext(item)) continue;
    if (isGateCheck(item) || isAdvisoryCheck(item, repo)) continue;
    const ctx = checkName(item);
    if (!ctx) return fail("unnamed-status-context");
    if (upper(item.state) !== "SUCCESS") {
      return fail(`status-context-not-success:${ctx}:${upper(item.state)}`);
    }
    statusContexts.push(ctx);
  }

  const checkRuns: Record<string, unknown>[] = [];
  let totalCount: number | null = null;
  for (const page of pages) {
    if (!isRecord(page)) return fail("malformed-check-runs-page");
    if (typeof page.total_count !== "number" || !Number.isInteger(page.total_count) || page.total_count < 0) {
      return fail("bad-check-runs-total-count");
    }
    if (totalCount === null) totalCount = page.total_count;
    else if (page.total_count !== totalCount) return fail("inconsistent-check-runs-total-count");
    if (!Array.isArray(page.check_runs)) return fail("check-runs-not-array");
    for (const cr of page.check_runs) {
      if (!isRecord(cr) || typeof cr.name !== "string" || cr.head_sha !== head) {
        return fail("check-run-head-mismatch");
      }
      checkRuns.push(cr);
    }
  }
  if (checkRuns.length !== totalCount) return fail("check-runs-count-mismatch");

  const checkRunIds: number[] = [];
  let nonGateCount = statusContexts.length;
  for (const cr of checkRuns) {
    const name = String(cr.name);
    if (isGateCheck({ name }) || isAdvisoryCheck({ name }, repo)) continue;
    nonGateCount += 1;
    if (upper(cr.status) !== "COMPLETED") return fail(`check-run-pending:${name}`);
    const conc = upper(cr.conclusion);
    if (conc !== "SUCCESS") {
      if (isBudgetRepo(repo) && conc === "SKIPPED") {
        // Cross-event PR-only skips in full-CI run are checked strictly against expectedPrOnlyJobs below;
        // on commit check-runs, fail closed unless every expected full job and PR-lane job succeeded.
      } else {
        return fail(`check-run-not-success:${name}:${conc}`);
      }
    }
    if (typeof cr.id === "number" && Number.isInteger(cr.id)) checkRunIds.push(cr.id);
  }
  if (nonGateCount === 0) return fail("no-non-gate-checks");

  if (!isBudgetRepo(repo)) {
    return {
      ok: true,
      detail: `${nonGateCount} check(s) passed`,
      ciIdentity: {
        head,
        ciRunId: null,
        ciRunAttempt: null,
        workflowId: null,
        workflowPath: null,
        event: null,
        expectedFullJobs: [],
        fullRunJobIds: [],
        checkRunIds,
        statusContexts,
        totalChecks: nonGateCount,
      },
    };
  }

  const budget = budgetFromChecks(rollup, pages, head);
  if (budget.state !== "ok" || !budget.runId) return fail(budget.detail);
  const ciRunNum = Number(budget.runId);
  if (!Number.isSafeInteger(ciRunNum) || ciRunNum <= 0) return fail("invalid-ci-run-id");
  if (!expectedFullJobs || expectedFullJobs.length === 0) return fail("expected-full-jobs-missing");
  if (!fullRunEvidence || !isRecord(fullRunEvidence.run) || !Array.isArray(fullRunEvidence.jobs)) {
    return fail("full-ci-run-evidence-missing");
  }

  const run = fullRunEvidence.run;
  if (run.id !== ciRunNum) return fail("full-ci-run-id-mismatch");
  if (run.head_sha !== head) return fail("full-ci-run-head-mismatch");
  if (upper(run.status) !== "COMPLETED" || upper(run.conclusion) !== "SUCCESS") {
    return fail("full-ci-run-not-success");
  }
  const runAttempt = run.run_attempt;
  if (typeof runAttempt !== "number" || !Number.isInteger(runAttempt) || runAttempt < 1) {
    return fail("full-ci-invalid-run-attempt");
  }
  const runRepo = isRecord(run.repository) && typeof run.repository.full_name === "string"
    ? run.repository.full_name.toLowerCase()
    : "";
  if (runRepo !== BUDGET_REPO) return fail("full-ci-wrong-repository");
  if (run.path !== ".github/workflows/ci.yml") return fail("full-ci-wrong-workflow-path");
  if (run.workflow_id !== undefined && typeof run.workflow_id !== "number") {
    return fail("full-ci-missing-workflow-id");
  }
  if (typeof run.workflow_id !== "number" || !Number.isInteger(run.workflow_id) || run.workflow_id <= 0) {
    return fail("full-ci-missing-workflow-id");
  }
  if (typeof expectedWorkflowId !== "number" || !Number.isInteger(expectedWorkflowId) || expectedWorkflowId <= 0) {
    return fail("full-ci-expected-workflow-id-missing");
  }
  if (run.workflow_id !== expectedWorkflowId) {
    return fail("full-ci-wrong-workflow-id");
  }
  if (run.event !== "workflow_dispatch") return fail("full-ci-wrong-event");

  if (fullRunEvidence.jobsPages !== undefined) {
    if (!Array.isArray(fullRunEvidence.jobsPages) || fullRunEvidence.jobsPages.length === 0) {
      return fail("full-ci-jobs-pages-invalid");
    }
    let pageTotal: number | null = null;
    let flattenedCount = 0;
    for (const page of fullRunEvidence.jobsPages) {
      if (!isRecord(page)) return fail("full-ci-jobs-page-malformed");
      if (typeof page.total_count !== "number" || !Number.isInteger(page.total_count) || page.total_count < 0) {
        return fail("full-ci-jobs-page-bad-total-count");
      }
      if (pageTotal === null) pageTotal = page.total_count;
      else if (page.total_count !== pageTotal) return fail("full-ci-jobs-pages-inconsistent-total-count");
      if (!Array.isArray(page.jobs)) return fail("full-ci-jobs-page-jobs-not-array");
      // The caller flattens pages in API order. Check every field used for authorization.
      for (const row of page.jobs) {
        const job = fullRunEvidence.jobs[flattenedCount++];
        if (!isRecord(row) || !isRecord(job) ||
            ["id", "name", "run_id", "run_attempt", "head_sha", "status", "conclusion"].some((key) => row[key] !== job[key])) {
          return fail("full-ci-jobs-page-mismatch");
        }
      }
    }
    if (flattenedCount !== pageTotal || fullRunEvidence.jobs.length !== pageTotal) {
      return fail("full-ci-jobs-total-count-mismatch");
    }
    if (fullRunEvidence.jobsTotalCount !== undefined && fullRunEvidence.jobsTotalCount !== pageTotal) {
      return fail("full-ci-jobs-total-count-mismatch");
    }
  } else {
    if (
      typeof fullRunEvidence.jobsTotalCount !== "number" ||
      !Number.isInteger(fullRunEvidence.jobsTotalCount) ||
      fullRunEvidence.jobsTotalCount < 0
    ) {
      return fail("full-ci-jobs-total-count-missing");
    }
    if (fullRunEvidence.jobs.length !== fullRunEvidence.jobsTotalCount) {
      return fail("full-ci-jobs-total-count-mismatch");
    }
  }

  const expectedSet = new Set(expectedFullJobs);
  const prOnlySet = new Set(expectedPrOnlyJobs);
  const seenFull = new Map<string, string>();
  const seenPrOnly = new Set<string>();
  const seenJobIds = new Set<number>();
  const provenDispatchSkips = new Map<number, string>();
  const fullRunJobIds: number[] = [];

  for (const job of fullRunEvidence.jobs) {
    if (!isRecord(job) || typeof job.name !== "string" || job.name === "") {
      return fail("full-ci-malformed-job");
    }
    if (typeof job.id !== "number" || !Number.isInteger(job.id) || job.id <= 0) {
      return fail(`full-ci-malformed-job-id:${job.name}`);
    }
    if (seenJobIds.has(job.id)) return fail(`full-ci-duplicate-job-id:${job.id}`);
    seenJobIds.add(job.id);
    if (job.run_id !== ciRunNum) return fail(`full-ci-mixed-run-job:${job.name}`);
    if (job.run_attempt !== runAttempt) return fail(`full-ci-cross-attempt-job:${job.name}`);
    if (job.head_sha !== head) return fail(`full-ci-job-head-mismatch:${job.name}`);
    const jStatus = upper(job.status);
    const jConc = upper(job.conclusion);
    if (expectedSet.has(job.name)) {
      if (seenFull.has(job.name)) return fail(`full-ci-duplicate-job:${job.name}`);
      if (jStatus !== "COMPLETED" || jConc !== "SUCCESS") {
        return fail(`full-ci-job-not-success:${job.name}:${jConc}`);
      }
      seenFull.set(job.name, jConc);
    } else if (prOnlySet.has(job.name)) {
      if (seenPrOnly.has(job.name)) return fail(`full-ci-duplicate-pr-only-job:${job.name}`);
      if (jStatus !== "COMPLETED" || jConc !== "SKIPPED") {
        return fail(`full-ci-pr-only-job-unexpected-state:${job.name}:${jConc}`);
      }
      seenPrOnly.add(job.name);
      provenDispatchSkips.set(job.id, job.name);
    } else {
      return fail(`full-ci-unknown-job:${job.name}`);
    }
    fullRunJobIds.push(job.id);
  }

  for (const reqJob of expectedFullJobs) {
    if (!seenFull.has(reqJob)) return fail(`full-ci-missing-job:${reqJob}`);
  }

  const seenCheckRunIds = new Set<number>();
  const seenDispatchCheckRunNames = new Set<string>();
  for (const cr of checkRuns) {
    if (typeof cr.id !== "number" || !Number.isInteger(cr.id) || cr.id <= 0) {
      return fail(`check-run-missing-id:${String(cr.name)}`);
    }
    if (seenCheckRunIds.has(cr.id)) {
      return fail(`check-run-duplicate-id:${cr.id}`);
    }
    seenCheckRunIds.add(cr.id);
    const pUrl = parseRunJobUrl(cr.details_url);
    if (pUrl && pUrl.runId === ciRunNum) {
      if (pUrl.jobId !== cr.id) return fail(`check-run-job-id-mismatch:${String(cr.name)}`);
      if (seenDispatchCheckRunNames.has(String(cr.name))) {
        return fail(`check-run-duplicate-dispatch-job:${String(cr.name)}`);
      }
      seenDispatchCheckRunNames.add(String(cr.name));
    }
  }

  const prLaneRunIds = new Set<number>();
  for (const prLaneJob of ["fast", "guard"]) {
    const matches = checkRuns.filter((cr) => cr.name === prLaneJob);
    const successMatches = matches.filter((cr) => upper(cr.status) === "COMPLETED" && upper(cr.conclusion) === "SUCCESS");
    const skipMatches = matches.filter((cr) => upper(cr.status) === "COMPLETED" && upper(cr.conclusion) === "SKIPPED");
    if (successMatches.length !== 1) {
      return fail(`pr-lane-check-missing-or-failed:${prLaneJob}`);
    }
    const win = successMatches[0];
    const winUrl = parseRunJobUrl(win.details_url);
    if (winUrl && winUrl.runId === ciRunNum) {
      return fail(`pr-lane-check-from-dispatch-run:${prLaneJob}`);
    }
    if (winUrl) {
      if (winUrl.jobId !== win.id) return fail(`pr-lane-check-job-id-mismatch:${prLaneJob}`);
      prLaneRunIds.add(winUrl.runId);
    }
    if (skipMatches.length > 1) {
      return fail(`pr-lane-duplicate-skip:${prLaneJob}`);
    }
    if (skipMatches.length === 1) {
      const sk = skipMatches[0];
      const skUrl = parseRunJobUrl(sk.details_url);
      if (!skUrl || skUrl.runId !== ciRunNum || skUrl.jobId !== sk.id || provenDispatchSkips.get(sk.id as number) !== prLaneJob) {
        return fail(`pr-lane-unproven-skip:${prLaneJob}`);
      }
    }
  }

  const seenPrSkipped = new Set<string>();
  const seenDispatchSkipped = new Set<number>();
  for (const cr of checkRuns) {
    const name = String(cr.name);
    if (isGateCheck({ name })) continue;
    if (upper(cr.conclusion) !== "SKIPPED") continue;
    const pUrl = parseRunJobUrl(cr.details_url);
    if (!pUrl || pUrl.jobId !== cr.id) {
      return fail(`check-run-unproven-skip:${name}`);
    }
    if (pUrl.runId === ciRunNum) {
      if (provenDispatchSkips.get(cr.id as number) !== name) {
        return fail(`check-run-unproven-dispatch-skip:${name}`);
      }
      if (seenDispatchSkipped.has(cr.id as number)) {
        return fail(`check-run-duplicate-dispatch-skip:${name}`);
      }
      seenDispatchSkipped.add(cr.id as number);
    } else {
      if (prOnlySet.has(name)) {
        return fail(`check-run-pr-only-skipped-outside-dispatch:${name}`);
      }
      if (!prLaneRunIds.has(pUrl.runId) || !isSkippedFullJobExpression(name, expectedSet)) {
        return fail(`check-run-unexpected-skip:${name}`);
      }
      const dedupKey = `${pUrl.runId}:${name}`;
      if (seenPrSkipped.has(dedupKey)) {
        return fail(`check-run-duplicate-pr-skip:${name}`);
      }
      seenPrSkipped.add(dedupKey);
    }
  }

  return {
    ok: true,
    detail: `full CI run ${ciRunNum} attempt ${runAttempt} (${expectedFullJobs.length} jobs) + PR checks passed`,
    ciIdentity: {
      head,
      ciRunId: budget.runId,
      ciRunAttempt: runAttempt,
      workflowId: run.workflow_id,
      workflowPath: run.path,
      event: run.event,
      expectedFullJobs: [...expectedFullJobs],
      fullRunJobIds,
      checkRunIds,
      statusContexts,
      totalChecks: nonGateCount,
    },
  };
}
