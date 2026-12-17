// GitHub PR check classification, cartwmic/dotfiles same-run budget verification, check polling, and fresh PR/check reads.
// Personal profile only. Uses only `export function` and `export type` so tests/t3-workflows/ts_loader.js loads it directly.
import * as timers from "node:timers/promises";

export type CheckRunner = (bin: string, args: string[], opts: { timeout: number }) => Promise<{ code: number | null; stdout: string; stderr: string }>;
export type BudgetVerdict = { state: "ok" | "pending" | "refuse"; kind: string; runId: string | null; detail: string };

const TARGET_BRANCH = "main";
const BUDGET_REPO = "cartwmic/dotfiles";
/** Advisory checks reported for visibility that must never block merges (neither in branch protection nor in the merge gate). */
const ADVISORY_CHECKS = new Set(["ci-time-budget", "reached-lines"]);
/** On the budget repo (AGENT-323) the PR timer is `fast-time-budget`, advisory; `ci-time-budget` there is the required full-suite check. */
const BUDGET_REPO_ADVISORY_CHECKS = new Set(["fast-time-budget", "reached-lines"]);
/** The budget repo's own names: the full suite's `tests` and `ci-time-budget`. They never count as ordinary checks there; requiredBudget reads them. */
const RESERVED_CHECKS = new Set(["ci-time-budget", "tests"]);
const RUN_URL = /^https:\/\/github\.com\/cartwmic\/dotfiles\/actions\/runs\/(\d+)\/job\/\d+/i;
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
