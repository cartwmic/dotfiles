// GitHub PR check classification, cartwmic/dotfiles full CI verification, check polling, and fresh PR/check reads.
// Personal profile only. Uses only `export function` and `export type` so tests/t3-workflows/ts_loader.js loads it directly.
import { execFile } from "node:child_process";
import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import * as timers from "node:timers/promises";

export type CheckRunner = (bin: string, args: string[], opts: { timeout: number }) => Promise<{ code: number | null; stdout: string; stderr: string }>;
export type BudgetVerdict = { state: "ok" | "pending" | "refuse"; kind: string; runId: string | null; detail: string };
/** For reruns, jobs and their pagination proof cover every attempt (filter=all). */
export type FullRunEvidence = {
  run: Record<string, unknown>;
  jobs: Array<Record<string, unknown>>;
  jobsTotalCount?: number;
  jobsPages?: Array<Record<string, unknown>>;
};
const TARGET_BRANCH = "main";
const DOTFILES = "cartwmic/dotfiles";
// Historical heads can still be read by pr-body-check. Only the old workflow
// published advisory jobs. Current PRs require the aggregate and PR checks together.
const PR_CHECKS = ["ci-ok", "pr-checks"];
const LEGACY_CHECKS = ["ci-time-budget", "tests"];
const RESERVED_CHECKS = new Set([...PR_CHECKS, ...LEGACY_CHECKS]);
const RUN_JOB_URL = /^https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/actions\/runs\/(\d+)\/job\/(\d+)(?:[/?#].*)?$/i;
const HEX_HEAD = /^[0-9a-f]+$/;
const CI_TEXT = {
  "budget-absent": "Waiting for the legacy CI timer.",
  "failed-no-run": "Legacy CI failed without a run ID.",
  missing: "Full CI checks missing. Check the pull request run.",
  ambiguous: "Cannot verify a single full CI run for this head.",
  running: "Full CI is still running (run <run-id>).",
  queued: "Full CI is queued.",
  failed: "Full CI failed in run <run-id>.",
};

const isRecord = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const isDotfiles = (repo?: string): boolean => (repo ?? "").toLowerCase() === DOTFILES;
const upper = (v: unknown): string => String(v ?? "").toUpperCase();
const checkName = (c: unknown): string => String(((c ?? {}) as Record<string, unknown>).context ?? ((c ?? {}) as Record<string, unknown>).name ?? "");
const isStatusContext = (c: Record<string, unknown>): boolean => "state" in c || "context" in c || c.__typename === "StatusContext";
const isReservedEntry = (c: unknown): c is Record<string, unknown> => !!c && typeof c === "object" && RESERVED_CHECKS.has(checkName(c));
const textFor = (key: keyof typeof CI_TEXT, runId?: string): string => CI_TEXT[key].split("<run-id>").join(runId ?? "");
const verdict = (state: BudgetVerdict["state"], kind: string, runId: string | null, detail: string): BudgetVerdict => ({ state, kind, runId, detail });
const ambiguousCi = (): BudgetVerdict => verdict("refuse", "ambiguous", null, textFor("ambiguous"));
function trackedChecks(rollup: unknown[], repo?: string, includeGate = false): unknown[] {
  const current = isDotfiles(repo) && !rollup.some(c => LEGACY_CHECKS.includes(checkName(c))) && rollup.some(c => PR_CHECKS.includes(checkName(c)));
  return rollup.filter(c => (includeGate || !isGateCheck(c)) && (current || !isLegacyAdvisory(c, repo)));
}

const ordinaryChecks = (rollup: unknown[], repo?: string, includeGate = false): unknown[] =>
  trackedChecks(rollup, repo, includeGate).filter(c => !isDotfiles(repo) || !LEGACY_CHECKS.includes(checkName(c)));

function runIdOf(c: Record<string, unknown>): string | null {
  const parsed = parseRunJobUrl(c.detailsUrl);
  return parsed ? String(parsed.runId) : null;
}

function parseRunJobUrl(url: unknown, repo = DOTFILES): { runId: number; jobId: number } | null {
  if (typeof url !== "string") return null;
  const m = RUN_JOB_URL.exec(url);
  if (!m || m[1].toLowerCase() !== repo.toLowerCase()) return null;
  const runId = Number(m[2]);
  const jobId = Number(m[3]);
  if (!Number.isSafeInteger(runId) || runId <= 0 || !Number.isSafeInteger(jobId) || jobId <= 0) return null;
  return { runId, jobId };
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

/** Only older heads and other repositories have advisory jobs. */
function isLegacyAdvisory(c: unknown, repo?: string): boolean {
  return ["reached-lines", isDotfiles(repo) ? "fast-time-budget" : "ci-time-budget"].includes(checkName(c));
}

/** Both jobs must succeed in one Actions run. Either legacy name pins the old rules, even if the new pair is green. */
export function requiredBudget(rollup: unknown): BudgetVerdict {
  const candidates = (Array.isArray(rollup) ? rollup : []).filter(isReservedEntry);
  const legacy = candidates.filter(c => LEGACY_CHECKS.includes(checkName(c)));
  const reserved = legacy.length ? legacy : candidates;
  const missing = () => verdict("refuse", "missing", null, textFor("missing"));
  const failed = (run: string) => verdict("refuse", "failed", run, textFor("failed", run));
  if (reserved.some(isStatusContext)) return ambiguousCi();
  const open = reserved.find((c) => upper(c.status) !== "COMPLETED");
  if (open) {
    const run = runIdOf(open);
    return run ? verdict("pending", "running", run, textFor("running", run)) : verdict("pending", "queued", null, textFor("queued"));
  }
  const budgets = reserved.filter((c) => checkName(c) === (legacy.length ? "ci-time-budget" : "ci-ok"));
  const tests = reserved.filter((c) => checkName(c) === (legacy.length ? "tests" : "pr-checks"));
  if (budgets.length > 1 || tests.length > 1) return ambiguousCi();
  if (!legacy.length && (!budgets.length || !tests.length)) return missing();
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
  if (!budgetRun) return ambiguousCi();
  if (tests.length === 0) return missing();
  const testsRun = runIdOf(tests[0]);
  if (!testsRun || testsRun !== budgetRun) return ambiguousCi();
  if (!legacy.length && parseRunJobUrl(tests[0].detailsUrl)?.jobId === parseRunJobUrl(budget.detailsUrl)?.jobId) return ambiguousCi();
  for (const c of [tests[0], budget]) {
    if (upper(c.conclusion) === "SKIPPED") return missing();
    if (upper(c.conclusion) !== "SUCCESS") return failed(budgetRun);
  }
  return verdict("ok", "ok", budgetRun, `full CI passed in run ${budgetRun}`);
}

function jobsPageProblem(fullRunEvidence: FullRunEvidence): string | null {
  if (fullRunEvidence.jobsPages !== undefined) {
    if (!Array.isArray(fullRunEvidence.jobsPages) || fullRunEvidence.jobsPages.length === 0) {
      return "full-ci-jobs-pages-invalid";
    }
    let pageTotal: number | null = null;
    let flattenedCount = 0;
    for (const page of fullRunEvidence.jobsPages) {
      if (!isRecord(page)) return "full-ci-jobs-page-malformed";
      if (typeof page.total_count !== "number" || !Number.isInteger(page.total_count) || page.total_count < 0) {
        return "full-ci-jobs-page-bad-total-count";
      }
      if (pageTotal === null) pageTotal = page.total_count;
      else if (page.total_count !== pageTotal) return "full-ci-jobs-pages-inconsistent-total-count";
      if (!Array.isArray(page.jobs)) return "full-ci-jobs-page-jobs-not-array";
      // The caller flattens pages in API order. Check every field used for authorization.
      for (const row of page.jobs) {
        const job = fullRunEvidence.jobs[flattenedCount++];
        if (!isRecord(row) || !isRecord(job) ||
            ["id", "name", "run_id", "run_attempt", "head_sha", "status", "conclusion"].some((key) => row[key] !== job[key])) {
          return "full-ci-jobs-page-mismatch";
        }
      }
    }
    if (flattenedCount !== pageTotal || fullRunEvidence.jobs.length !== pageTotal) {
      return "full-ci-jobs-total-count-mismatch";
    }
    if (fullRunEvidence.jobsTotalCount !== undefined && fullRunEvidence.jobsTotalCount !== pageTotal) {
      return "full-ci-jobs-total-count-mismatch";
    }
  } else {
    if (
      typeof fullRunEvidence.jobsTotalCount !== "number" ||
      !Number.isInteger(fullRunEvidence.jobsTotalCount) ||
      fullRunEvidence.jobsTotalCount < 0
    ) {
      return "full-ci-jobs-total-count-missing";
    }
    if (fullRunEvidence.jobs.length !== fullRunEvidence.jobsTotalCount) {
      return "full-ci-jobs-total-count-mismatch";
    }
  }

  return null;
}

type Row = Record<string, unknown>;
type RetryOverride = { runId: number; failedAttempts: number[]; latestAttempt: number };
type Selection = { ok: true; checks: Row[]; rollup: unknown[]; overrides: RetryOverride[] } | { ok: false; detail: string };

function checkPages(pages: unknown, head: string, repo: string): { checks: Row[]; runIds: Set<number> } | { detail: string } {
  if (typeof head !== "string" || !HEX_HEAD.test(head)) return { detail: "invalid-head-sha" };
  if (!Array.isArray(pages) || pages.length === 0) return { detail: "check-runs-pages-missing" };
  const checks: Row[] = [];
  const ids = new Set<number>();
  const runIds = new Set<number>();
  let total: number | undefined;
  for (const page of pages) {
    if (!isRecord(page) || !Array.isArray(page.check_runs)) return { detail: "malformed-check-runs-page" };
    const count = page.total_count;
    if (typeof count !== "number" || !Number.isSafeInteger(count) || count < 0 || (total !== undefined && total !== count)) {
      return { detail: "bad-check-runs-total-count" };
    }
    total = count;
    for (const cr of page.check_runs) {
      if (!isRecord(cr) || typeof cr.name !== "string" || cr.head_sha !== head) return { detail: "check-run-head-mismatch" };
      const url = parseRunJobUrl(cr.details_url, repo);
      if (isRecord(cr.app) && cr.app.slug === "github-actions" && !url) return { detail: "check-run-invalid-url" };
      if (url) {
        if (cr.id == null) return { detail: "check-run-missing-id" };
        if (url.jobId !== cr.id) return { detail: "check-run-job-id-mismatch" };
        runIds.add(url.runId);
      }
      if (typeof cr.id === "number") {
        if (ids.has(cr.id)) return { detail: "check-run-duplicate-id:" + cr.id };
        ids.add(cr.id);
      }
      checks.push(cr);
    }
  }
  return checks.length === total ? { checks, runIds } : { detail: "check-runs-count-mismatch" };
}

function matchesRunIdentity(run: unknown, repo: string, head: string): run is Row & { id: number; run_attempt: number } {
  return isRecord(run) && typeof run.id === "number" && Number.isSafeInteger(run.id) && run.id > 0 &&
    typeof run.run_attempt === "number" && Number.isSafeInteger(run.run_attempt) && run.run_attempt > 0 &&
    isRecord(run.repository) && typeof run.repository.full_name === "string" &&
    run.repository.full_name.toLowerCase() === repo.toLowerCase() && run.head_sha === head;
}

function completedSuccessfully(run: Row): boolean {
  return upper(run.status) === "COMPLETED" && upper(run.conclusion) === "SUCCESS";
}

// CheckRuns have no attempt number. Join every one to the Actions jobs?filter=all
// response by ID. Only an authoritative completed run can supersede older jobs.
// Never infer ordering from a check ID, list order, a name, or a timestamp.
function selectAttempts(rollup: unknown[], checks: Row[], head: string, repo: string, histories: FullRunEvidence[]): Selection {
  if (!histories.length) return { ok: true, checks, rollup, overrides: [] };
  const stale = new Set<number>();
  const verified = new Map<number, Row>();
  const overrides: RetryOverride[] = [];
  const fail = (detail: string): Selection => ({ ok: false, detail });
  const seenRuns = new Set<number>();
  for (const history of histories) {
    if (!isRecord(history) || !Array.isArray(history.jobs)) return fail("invalid-retry-evidence");
    const { run, jobs } = history;
    if (!matchesRunIdentity(run, repo, head) || run.run_attempt < 2 || !completedSuccessfully(run) || seenRuns.has(run.id)) return fail("retry-run-not-verified");
    const { id, run_attempt: latest } = run;
    seenRuns.add(id);
    const problem = jobsPageProblem(history);
    if (problem) return fail(problem);
    const byId = new Map<number, Row>();
    for (const cr of checks) {
      const url = parseRunJobUrl(cr.details_url, repo);
      if (url?.runId !== id) continue;
      byId.set(url.jobId, cr);
      verified.set(url.jobId, cr);
    }
    const attempts = new Set<number>();
    const failed = new Set<number>();
    const current = new Map<string, string>();
    // A failed-only rerun carries forward the last successful job of each name.
    const last = new Map<string, number>();
    for (const job of jobs) {
      if (!isRecord(job) || typeof job.name !== "string" || typeof job.run_attempt !== "number") return fail("invalid-retry-job");
      last.set(job.name, Math.max(last.get(job.name) ?? 0, job.run_attempt));
    }
    const earlier = new Map<string, boolean>();
    for (const job of jobs) {
      if (!isRecord(job) || typeof job.id !== "number" || typeof job.name !== "string" || !job.name) return fail("invalid-retry-job");
      const cr = byId.get(job.id);
      const attempt = job.run_attempt;
      if (!cr || cr.name !== job.name || job.head_sha !== head || job.run_id !== id ||
          typeof attempt !== "number" || !Number.isSafeInteger(attempt) || attempt < 1 || attempt > latest ||
          (cr.run_attempt !== undefined && cr.run_attempt !== attempt) || (cr.run_id !== undefined && cr.run_id !== id) ||
          upper(job.status) !== "COMPLETED" || upper(cr.status) !== "COMPLETED" ||
          typeof job.conclusion !== "string" || !job.conclusion || upper(cr.conclusion) !== upper(job.conclusion)) return fail("retry-job-mismatch");
      byId.delete(job.id);
      attempts.add(attempt);
      const result = upper(job.conclusion);
      if (last.get(job.name) === attempt) {
        if (current.has(job.name) || !["SUCCESS", "SKIPPED"].includes(result)) return fail("retry-job-not-clean:" + job.name);
        current.set(job.name, result);
      } else {
        stale.add(job.id);
        earlier.set(job.name, earlier.get(job.name) || result !== "SKIPPED");
        if (result !== "SUCCESS" && result !== "SKIPPED") failed.add(attempt);
      }
    }
    if (attempts.size !== latest || byId.size) return fail("incomplete-retry-history");
    for (const [name, ran] of earlier) {
      if (!current.has(name)) return fail("retry-missing-job:" + name);
      if (ran && current.get(name) !== "SUCCESS") return fail("retry-job-skipped:" + name);
    }
    if (failed.size) overrides.push({ runId: id, failedAttempts: [...failed].sort((a, b) => a - b), latestAttempt: latest });
  }

  // The PR summary can repeat a stale check. Keep all status contexts and
  // unrelated runs, even if their names coincide with a superseded job.
  const kept: unknown[] = [];
  for (const c of rollup) {
    if (isRecord(c) && !isStatusContext(c)) {
      const url = parseRunJobUrl(c.detailsUrl, repo);
      if (url && seenRuns.has(url.runId)) {
        const row = verified.get(url.jobId);
        if (!row || c.name !== row.name || c.detailsUrl !== row.details_url ||
            upper(c.status) !== upper(row.status) || upper(c.conclusion) !== upper(row.conclusion)) return fail("retry-rollup-mismatch");
        if (stale.has(url.jobId)) continue;
      }
    }
    kept.push(c);
  }
  return { ok: true, checks: checks.filter((cr) => !stale.has(cr.id as number)), rollup: kept, overrides };
}

/** All check pages must be complete before any old attempt can be removed. */
export function budgetFromChecks(rollup: unknown, pages: unknown, head: string, histories: FullRunEvidence[] = []): BudgetVerdict {
  const rows = checkPages(pages, head, DOTFILES);
  if ("detail" in rows || !Array.isArray(histories)) return ambiguousCi();
  const selected = selectAttempts(Array.isArray(rollup) ? rollup : [], rows.checks, head, DOTFILES, histories);
  return selected.ok ? ciForRows(selected.rollup, selected.checks) : ambiguousCi();
}

function ciForRows(rollup: unknown[], runs: Row[]): BudgetVerdict {
  const mapped: Record<string, unknown>[] = [];
  for (const run of runs) {
    if (!RESERVED_CHECKS.has(String(run.name))) continue;
    const { status, conclusion, details_url: url } = run;
    if (typeof status !== "string" || (conclusion != null && typeof conclusion !== "string") || (url != null && typeof url !== "string")) return ambiguousCi();
    mapped.push({ name: run.name, status: status.toUpperCase(), conclusion: String(conclusion ?? "").toUpperCase(), detailsUrl: String(url ?? "") });
  }
  if (rollup.some(c => LEGACY_CHECKS.includes(checkName(c))) && !mapped.some(c => LEGACY_CHECKS.includes(checkName(c)))) return ambiguousCi();
  const summary = rollup.filter((c) => isReservedEntry(c) && isStatusContext(c));
  return requiredBudget([...mapped, ...summary]);
}

/** AGENT-323: reads the head's check list (every page) and returns its same-run pair. "unreadable" when gh fails or answers no JSON. A head that is not hex never reaches gh, and nothing falls back to the summary or another head. */
async function headCi(run: CheckRunner, head: string, rollup: unknown): Promise<BudgetVerdict | "unreadable"> {
  if (!HEX_HEAD.test(head)) return ambiguousCi();
  const got = await ghJson(run, ["api", "--paginate", "--slurp", `repos/${DOTFILES}/commits/${head}/check-runs?filter=all&per_page=100`]);
  return got.ok ? budgetFromChecks(rollup, got.data, head) : "unreadable";
}

/** True when any non-advisory check other than the gate's own is still running; on dotfiles, also while its same-run pair is pending. */
export function checksPending(rollup: unknown, repo?: string, ci?: BudgetVerdict): boolean {
  if (!Array.isArray(rollup)) return false;
  const ordinaryPending = ordinaryChecks(rollup, repo).some((c) => !c || typeof c !== "object" || isPending(c as Record<string, unknown>));
  return ordinaryPending || (isDotfiles(repo) && (ci ?? requiredBudget(rollup)).state === "pending");
}

function checkFailed(c: unknown): boolean {
  if (!isRecord(c)) return true;
  if (isStatusContext(c)) return upper(c.state) !== "SUCCESS" || "conclusion" in c;
  return upper(c.status) !== "COMPLETED" || !["SUCCESS", "SKIPPED", "NEUTRAL"].includes(upper(c.conclusion));
}

/** Fails closed: an unreadable rollup, or one with no check but the gate's own or advisory checks, is not clean. A repo with no CI cannot pass the gate by having nothing to run. On dotfiles the same-run pair is checked first, then the ordinary checks. */
export function checksAreClean(rollup: unknown, repo?: string, ci?: BudgetVerdict, includeGate = false): { ok: boolean; detail: string } {
  if (!Array.isArray(rollup)) return { ok: false, detail: "check list unreadable" };
  if (rollup.length === 0) return { ok: false, detail: "no-checks" };
  if (isDotfiles(repo)) {
    const pair = ci ?? requiredBudget(rollup);
    if (pair.state !== "ok") return { ok: false, detail: pair.detail };
  }
  const others = ordinaryChecks(rollup, repo, includeGate);
  if (others.length === 0) return { ok: false, detail: "no-checks" };
  const bad = others.filter(checkFailed);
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
    const fields = isDotfiles(repo) ? "state,statusCheckRollup,baseRefName,headRefOid" : "state,statusCheckRollup,baseRefName";
    let lastPending = "";
    let failures = 0;
    for (;;) {
      const got = await ghJson(run, ["pr", "view", prUrl, "--json", fields]);
      const parsed = got.ok ? (got.data as Record<string, unknown> | null) : null;
      const badRollup = !parsed || (parsed.state === "OPEN" && !Array.isArray(parsed.statusCheckRollup));
      // On dotfiles the same-run pair is read from the head's own check list (AGENT-323). Unreadable resets only when both reads succeed.
      const ci = !badRollup && parsed!.state === "OPEN" && isDotfiles(repo)
        ? await headCi(run, String(parsed!.headRefOid ?? ""), parsed!.statusCheckRollup)
        : null;
      if (badRollup || ci === "unreadable") {
        if (++failures >= 3) return { state: "error", detail: !parsed ? "gh pr view failed 3 times" : "check list unreadable 3 times" };
      } else {
        failures = 0;
        if (parsed!.state !== "OPEN") return { state: "closed", detail: `state=${parsed!.state}` };
        const target = targetProblem(parsed!.baseRefName);
        if (target) return { state: target.kind === "wrong-target" ? "wrong-target" : "error", detail: target.detail };
        const rollup = parsed!.statusCheckRollup as unknown[];
        // Keep reserved checks in `others` here so a pair-only PR advances to readPrChecks (`pr-not-ready`: `no-checks`) rather than blocking early as `no-checks`.
        const others = trackedChecks(rollup, repo);
        const settling = others.length === 0 && Date.now() - t0 < settle;
        if (others.length === 0 && !settling) return { state: "no-checks", detail: "no-checks" };
        if (!checksPending(rollup, repo, ci ?? undefined) && !settling) return { state: "ready", detail: `${others.length} check(s)` };
        lastPending = ci && ci.state === "pending" ? ci.detail : "";
      }
      if (Date.now() - t0 >= max) return { state: "timeout", detail: lastPending || "checks did not finish" };
      await timers.setTimeout(poll);
    }
  })();
}

/** Log only overrides actually accepted at an I/O boundary. One record per run. */
export function recordRetryOverrides(repo: string, head: string, overrides: RetryOverride[] = []): void {
  if (!overrides.length) return;
  const file = process.env.CI_RETRY_RECONCILE_LOG || join(homedir(), ".local/state/agent-ops/ci-retry-reconcile.jsonl");
  mkdirSync(dirname(file), { recursive: true, mode: 0o700 });
  for (const entry of overrides) {
    const row = { at: new Date().toISOString(), action: "ci-retry-reconcile", outcome: "superseded", repo, head, ...entry };
    appendFileSync(file, JSON.stringify(row) + "\n", { mode: 0o600 });
  }
}

/** The merge gate ignores its own status. The independent body check must still verify it. */
export function readHeadChecks(run: CheckRunner, repo: string, head: string, rollup: unknown, includeGate = false): Promise<{ ok: boolean; detail: string }> {
  return (async () => {
    const fail = (detail: string) => ({ ok: false, detail });
    if (!Array.isArray(rollup) || !rollup.length) return fail("no-checks");
    if (!/^[\w.-]+\/[\w.-]+$/.test(repo) || typeof head !== "string" || !HEX_HEAD.test(head)) return fail("invalid-repo-or-head");
    if (!isDotfiles(repo) && !rollup.some((c) => isRecord(c) && parseRunJobUrl(c.detailsUrl, repo))) {
      return checksAreClean(rollup, repo, undefined, includeGate);
    }
    const got = await ghJson(run, ["api", "--paginate", "--slurp", `repos/${repo}/commits/${head}/check-runs?filter=all&per_page=100`]);
    if (!got.ok) return fail("check list unreadable");
    const rows = checkPages(got.data, head, repo);
    if ("detail" in rows) return fail(rows.detail);

    // Read current run metadata even if a queued rerun has no CheckRuns yet.
    for (const item of rollup) {
      const url = isRecord(item) && !isStatusContext(item) && parseRunJobUrl(item.detailsUrl, repo);
      if (url && !rows.checks.some((cr) => cr.id === url.jobId && parseRunJobUrl(cr.details_url, repo)?.runId === url.runId)) return fail("check-run-missing");
    }
    const histories: FullRunEvidence[] = [];
    for (const id of rows.runIds) {
      const path = `repos/${repo}/actions/runs/${id}`;
      const meta = await ghJson(run, ["api", path]);
      if (!meta.ok || !matchesRunIdentity(meta.data, repo, head) || meta.data.id !== id) return fail("workflow-run-not-clean:" + id);
      const current = isDotfiles(repo) && !rows.checks.some(c => LEGACY_CHECKS.includes(checkName(c))) && rows.checks.some(c =>
        PR_CHECKS.includes(String(c.name)) && parseRunJobUrl(c.details_url, repo)?.runId === id);
      if (current && (meta.data.event !== "pull_request" || meta.data.path !== ".github/workflows/ci.yml" ||
          !completedSuccessfully(meta.data))) return fail("pr-workflow-not-clean:" + id);
      // On the first attempt the individual checks decide. GitHub includes
      // advisory jobs in the aggregate, even while only those jobs are pending.
      if (meta.data.run_attempt === 1) continue;
      if (!completedSuccessfully(meta.data)) return fail("workflow-run-not-clean:" + id);
      const all = await ghJson(run, ["api", "--paginate", "--slurp", path + "/jobs?filter=all&per_page=100"]);
      if (!all.ok || !Array.isArray(all.data) || !all.data.every(isRecord)) return fail("retry-jobs-unreadable");
      const jobs = all.data.flatMap((p) => p.jobs);
      if (!jobs.every(isRecord)) return fail("retry-jobs-malformed");
      histories.push({ run: meta.data, jobs, jobsPages: all.data });
    }
    const selected = selectAttempts(rollup, rows.checks, head, repo, histories);
    if (!selected.ok) return selected;
    const ci = isDotfiles(repo) ? ciForRows(selected.rollup, selected.checks) : undefined;
    // The PR summary can be truncated. Never let an omitted failure on
    // another run disappear when the selected retry is green.
    const result = checksAreClean(selected.rollup, repo, ci, includeGate);
    if (!result.ok) return result;
    if (ordinaryChecks(selected.checks, repo, includeGate).some(checkFailed)) return fail("head-check-failed-or-pending");
    recordRetryOverrides(repo, head, selected.overrides);
    return result;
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
      const chk = await readHeadChecks(run, repo, head, parsed.statusCheckRollup);
      return chk.ok ? { ok: true, detail: `mergeable; ${chk.detail}`, head, body } : fail(chk.detail);
    } catch (err) {
      return fail(String(err).slice(0, 200));
    }
  })();
}

// Personal pr-body-check supplies the PR summary. Fetch check runs and retry evidence from GitHub.
export function verifyStdin(): Promise<void> {
  const gh: CheckRunner = (bin, args, opts) => new Promise((resolve) => {
    execFile(process.env.PR_BODY_CHECK_GH || bin, args, { ...opts, maxBuffer: 32 * 1024 * 1024 }, (err, stdout, stderr) => {
      resolve({ code: err ? 1 : 0, stdout, stderr });
    });
  });

  const { repo, head, rollup } = JSON.parse(readFileSync(0, "utf8"));
  return readHeadChecks(gh, repo, head, rollup, true).then((result) => console.log(JSON.stringify(result)));
}
