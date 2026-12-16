// Shared bar resolution and path-recheck client for `change.ts` and `merge-gate.ts`.
// Personal profile only. Written so tests/t3-workflows/ts_loader.js can load it: every runtime export is `export function`
// (no `export async function` or `export const`), and no standalone identifier named `ask` appears in code.
import * as fs from "node:fs";
import {
  loadBars,
  normalizeRepoPath,
  remoteOfPrUrl,
  remoteOfRepo,
  repoSlug,
  resolveBar,
  resolveBarWithPaths,
  sharedPathPatterns,
} from "../seats/load-bars.ts";

export interface BarCommandRunner {
  (bin: string, args: string[], opts: { timeout: number }): Promise<{ code: number | null; stdout: string; stderr: string; timedOut?: boolean }>;
}

export interface BarLogFn {
  (stageOrAction: string, outcome: string, durationMs?: number, extra?: Record<string, unknown>): void;
}

export interface ParsedPathsResult {
  ok: boolean;
  paths: string[];
  detail: string;
}

export interface RepoBarResult {
  kind: string;
  bar: string;
  baseBar: string;
  repo: string;
  remote: string;
  hasRules: boolean;
  escalated: boolean;
  matchedPaths: string[];
  detail: string;
}

export interface PrBarResult {
  kind: string;
  bar: string;
  baseBar: string;
  repo: string;
  prRemote: string;
  localRemote: string;
  hasRules: boolean;
  escalated: boolean;
  matchedPaths: string[];
  detail: string;
}

export interface RecheckResult {
  kind: string;
  bar: string;
  baseBar: string;
  escalated: boolean;
  matchedPaths: string[];
  pathCount: number;
  source: string;
  detail: string;
}

const SHA40 = /^[0-9a-f]{40}$/i;
const GH_PR = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)\/pull\/(\d+)(?:[/?#]|$)/;

function pushUnique(out: string[], item: string): void {
  if (!out.includes(item)) out.push(item);
}

/** Parses NUL-delimited `git diff --name-status -z -M -C` output, collecting both old and new paths of renames/copies and failing closed on truncation or invalid paths. */
export function parseNameStatusZ(stdout: string): ParsedPathsResult {
  if (stdout === "") return { ok: true, paths: [], detail: "" };
  if (!stdout.endsWith("\0")) return { ok: false, paths: [], detail: "git diff output was truncated" };
  const tokens = stdout.slice(0, -1).split("\0");
  const paths: string[] = [];
  let i = 0;
  while (i < tokens.length) {
    const status = tokens[i++] ?? "";
    if (!status) return { ok: false, paths: [], detail: "malformed empty git diff status" };
    if (/^[RC]\d*$/.test(status)) {
      const oldRaw = tokens[i++];
      const newRaw = tokens[i++];
      if (oldRaw === undefined || newRaw === undefined) return { ok: false, paths: [], detail: "truncated rename/copy entry in git diff" };
      const oldNorm = normalizeRepoPath(oldRaw);
      const newNorm = normalizeRepoPath(newRaw);
      if (!oldNorm || !newNorm) return { ok: false, paths: [], detail: "invalid path in git diff rename/copy" };
      pushUnique(paths, oldNorm);
      pushUnique(paths, newNorm);
    } else if (/^[ADMT]$/.test(status)) {
      const raw = tokens[i++];
      if (raw === undefined) return { ok: false, paths: [], detail: "truncated path entry in git diff" };
      const norm = normalizeRepoPath(raw);
      if (!norm) return { ok: false, paths: [], detail: "invalid path in git diff" };
      pushUnique(paths, norm);
    } else {
      return { ok: false, paths: [], detail: `unsupported git diff status ${status.slice(0, 16)}` };
    }
  }
  return { ok: true, paths, detail: "" };
}

/** Reads complete base..head changed paths from a local git repo/worktree. Fails closed on invalid SHAs, non-ancestry, command errors, or truncated output. */
export function readGitChangedPaths(dir: string, baseSha: string, headSha: string, run: BarCommandRunner): Promise<ParsedPathsResult> {
  return (async () => {
    if (!SHA40.test(baseSha) || !SHA40.test(headSha)) {
      return { ok: false, paths: [], detail: "invalid base or head commit sha" };
    }
    const base = baseSha.toLowerCase();
    const head = headSha.toLowerCase();
    try {
      const anc = await run("git", ["-C", dir, "merge-base", "--is-ancestor", base, head], { timeout: 30_000 });
      if (anc.code !== 0 || anc.timedOut) return { ok: false, paths: [], detail: "reviewed base is not an ancestor of head" };
      const diff = await run("git", ["-C", dir, "diff", "--name-status", "-z", "-M", "-C", `${base}..${head}`], { timeout: 30_000 });
      if (diff.code !== 0 || diff.timedOut) return { ok: false, paths: [], detail: `git diff failed (exit ${diff.code})` };
      return parseNameStatusZ(diff.stdout);
    } catch (err) {
      return { ok: false, paths: [], detail: String((err as Error)?.message ?? err).slice(0, 120) };
    }
  })();
}

/** Reads complete changed paths for a PR from local git when both commits exist there, else via GitHub PR metadata and paginated files with before/after head+base pinning. */
export function readPrChangedPaths(
  prUrl: string,
  baseSha: string,
  headSha: string,
  projectPath: string,
  run: BarCommandRunner,
): Promise<{ ok: boolean; kind: "ok" | "incomplete" | "head-moved"; paths: string[]; source: string; detail: string }> {
  return (async () => {
    if (!SHA40.test(baseSha) || !SHA40.test(headSha)) {
      return { ok: false, kind: "incomplete", paths: [], source: "invalid-sha", detail: "invalid base or head commit sha" };
    }
    const base = baseSha.toLowerCase();
    const head = headSha.toLowerCase();
    const local = projectPath.trim();
    if (local) {
      try {
        const hasBase = await run("git", ["-C", local, "cat-file", "-e", `${base}^{commit}`], { timeout: 15_000 });
        const hasHead = await run("git", ["-C", local, "cat-file", "-e", `${head}^{commit}`], { timeout: 15_000 });
        if (hasBase.code === 0 && hasHead.code === 0) {
          const gitRes = await readGitChangedPaths(local, base, head, run);
          if (!gitRes.ok) return { ok: false, kind: "incomplete", paths: [], source: "git", detail: gitRes.detail };
          return { ok: true, kind: "ok", paths: gitRes.paths, source: "git", detail: "" };
        }
      } catch {
        // Fall through to PR API read when local git check cannot run.
      }
    }
    const m = GH_PR.exec(prUrl.trim());
    if (!m) {
      return { ok: false, kind: "incomplete", paths: [], source: "none", detail: "changed paths unreadable: commits are not local and PR is not on github.com" };
    }
    const readMeta = async (fields: string): Promise<Record<string, unknown> | null> => {
      try {
        const res = await run("gh", ["pr", "view", prUrl, "--json", fields], { timeout: 30_000 });
        if (res.code !== 0 || res.timedOut) return null;
        const parsed = JSON.parse(res.stdout);
        return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : null;
      } catch {
        return null;
      }
    };
    const before = await readMeta("headRefOid,baseRefOid,changedFiles");
    if (!before) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR metadata unreadable during path recheck" };
    const beforeHead = typeof before.headRefOid === "string" ? before.headRefOid.toLowerCase() : "";
    const beforeBase = typeof before.baseRefOid === "string" ? before.baseRefOid.toLowerCase() : "";
    if (!SHA40.test(beforeHead)) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR headRefOid unreadable" };
    if (beforeHead !== head) return { ok: false, kind: "head-moved", paths: [], source: "github-api", detail: "PR head changed before path recheck" };
    if (!SHA40.test(beforeBase) || beforeBase !== base) {
      return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR baseRefOid does not match the reviewed base" };
    }
    if (typeof before.changedFiles !== "number" || !Number.isInteger(before.changedFiles) || before.changedFiles < 0) {
      return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR changedFiles count unreadable" };
    }
    let pages: unknown;
    try {
      const filesRes = await run("gh", ["api", "--paginate", "--slurp", `repos/${m[1]}/${m[2]}/pulls/${m[3]}/files?per_page=100`], { timeout: 30_000 });
      if (filesRes.code !== 0 || filesRes.timedOut) {
        return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR file list unreadable" };
      }
      pages = JSON.parse(filesRes.stdout);
    } catch {
      return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR file list was not valid JSON" };
    }
    if (!Array.isArray(pages) || !pages.every((p) => Array.isArray(p))) {
      return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR file list pages malformed" };
    }
    const entries = (pages as unknown[][]).flat();
    if (entries.length !== before.changedFiles) {
      return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: `PR file count mismatch (${entries.length} vs ${before.changedFiles})` };
    }
    const paths: string[] = [];
    // Repeated pages can hide a missing file even when the total count is right.
    const filenames = new Set<string>();
    for (const rawEntry of entries) {
      if (!rawEntry || typeof rawEntry !== "object" || Array.isArray(rawEntry)) {
        return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "malformed PR file entry" };
      }
      const entry = rawEntry as Record<string, unknown>;
      if (typeof entry.status !== "string" || !["added", "removed", "modified", "renamed", "copied", "changed", "unchanged"].includes(entry.status)) {
        return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR file status missing or unknown" };
      }
      const filename = typeof entry.filename === "string" ? normalizeRepoPath(entry.filename) : null;
      if (!filename) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR file entry missing valid filename" };
      if (filenames.has(filename)) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "duplicate PR filename" };
      filenames.add(filename);
      pushUnique(paths, filename);
      if (entry.status === "renamed") {
        const prev = typeof entry.previous_filename === "string" ? normalizeRepoPath(entry.previous_filename) : null;
        if (!prev) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "renamed PR file missing previous_filename" };
        pushUnique(paths, prev);
      } else if (entry.previous_filename !== undefined && entry.previous_filename !== null && entry.previous_filename !== "") {
        const prev = typeof entry.previous_filename === "string" ? normalizeRepoPath(entry.previous_filename) : null;
        if (!prev) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR file has invalid previous_filename" };
        pushUnique(paths, prev);
      }
    }
    const after = await readMeta("headRefOid,baseRefOid");
    if (!after) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR metadata unreadable after file list" };
    const afterHead = typeof after.headRefOid === "string" ? after.headRefOid.toLowerCase() : "";
    const afterBase = typeof after.baseRefOid === "string" ? after.baseRefOid.toLowerCase() : "";
    if (afterHead !== head) return { ok: false, kind: "head-moved", paths: [], source: "github-api", detail: "PR head moved while reading changed files" };
    if (afterBase !== base) return { ok: false, kind: "incomplete", paths: [], source: "github-api", detail: "PR base moved while reading changed files" };
    return { ok: true, kind: "ok", paths, source: "github-api", detail: "" };
  })();
}

function logPayloadDiffers(log: BarLogFn, stage: string, repo: string, resolvedBar: string, payloadBar: unknown): void {
  if (payloadBar !== undefined && payloadBar !== resolvedBar) {
    log(stage, "bar-payload-differs", undefined, { repo, bar: resolvedBar, payloadBar: String(payloadBar).slice(0, 20) });
  }
}

/** Resolves a repository's bar (with optional `intendedPaths`) for `change.ts`, ignoring caller `bar` assertions and failing closed on missing config/remote/unknown repo. */
export function resolveRepoBar(opts: {
  repoPath: string;
  intendedPaths?: readonly string[];
  payloadBar?: unknown;
  run: BarCommandRunner;
  log: BarLogFn;
}): Promise<RepoBarResult> {
  return (async () => {
    const t0 = Date.now();
    const none = (kind: string, detail: string, remote = "", repo = ""): RepoBarResult => ({
      kind, bar: "", baseBar: "", repo, remote, hasRules: false, escalated: false, matchedPaths: [], detail,
    });
    let bars;
    try {
      bars = loadBars();
    } catch (err) {
      opts.log("resolve-bar", "config-failed", Date.now() - t0);
      return none("config", String((err as Error).message ?? err).slice(0, 240));
    }
    const rem = await remoteOfRepo(opts.repoPath, opts.run);
    if (!rem.ok) {
      opts.log("resolve-bar", "bar-unknown", Date.now() - t0, { detail: rem.detail });
      return none("unknown", `cannot read the origin remote of ${opts.repoPath} (${rem.detail})`);
    }
    const repo = repoSlug(rem.remote);
    const remote = repo ? `${repo}` : "";
    const resolved = resolveBarWithPaths(bars, rem.remote, opts.intendedPaths ?? []);
    if (!resolved) {
      opts.log("resolve-bar", "bar-unknown", Date.now() - t0, { repo });
      return none("unknown", `no bar is known for ${repo || "this repo"}: add it to seats/bars.json`, remote, repo);
    }
    if (resolved.invalidPath !== null) {
      const shown = resolved.invalidPath.trim() ? resolved.invalidPath.slice(0, 120) : "(empty)";
      opts.log("resolve-bar", "bar-incomplete", Date.now() - t0, { repo, detail: "invalid intended path" });
      return none("incomplete", `invalid intended path: ${shown}`, remote, repo);
    }
    opts.log("resolve-bar", "bar-resolved", Date.now() - t0, {
      repo, bar: resolved.bar, base_bar: resolved.baseBar, escalated: resolved.escalated, matched_paths: resolved.matchedPaths, phase: "intended",
    });
    logPayloadDiffers(opts.log, "resolve-bar", repo, resolved.bar, opts.payloadBar);
    return {
      kind: "ok",
      bar: resolved.bar,
      baseBar: resolved.baseBar,
      repo,
      remote,
      hasRules: resolved.hasRules,
      escalated: resolved.escalated,
      matchedPaths: resolved.matchedPaths,
      detail: "",
    };
  })();
}

/** Rechecks a repo's bar against the actual complete `baseSha..headSha` git diff in `workDir`. */
export function recheckRepoBar(opts: {
  workDir: string;
  baseSha: string;
  headSha: string;
  repo: string;
  payloadBar?: unknown;
  run: BarCommandRunner;
  log: BarLogFn;
}): Promise<RecheckResult> {
  return (async () => {
    const t0 = Date.now();
    const fail = (detail: string): RecheckResult => {
      opts.log("recheck-bar", "bar-incomplete", Date.now() - t0, {
        phase: "actual", repo: opts.repo, base_sha: opts.baseSha, head_sha: opts.headSha, detail: detail.slice(0, 240),
      });
      return { kind: "incomplete", bar: "", baseBar: "", escalated: false, matchedPaths: [], pathCount: 0, source: "git", detail };
    };
    let bars;
    try {
      bars = loadBars();
    } catch (err) {
      return fail(String((err as Error).message ?? err).slice(0, 240));
    }
    const rem = await remoteOfRepo(opts.workDir, opts.run);
    if (!rem.ok) return fail(`cannot read origin remote (${rem.detail})`);
    const gitRes = await readGitChangedPaths(opts.workDir, opts.baseSha, opts.headSha, opts.run);
    if (!gitRes.ok) return fail(gitRes.detail);
    const resolved = resolveBarWithPaths(bars, rem.remote, gitRes.paths);
    if (!resolved || resolved.invalidPath !== null) return fail("cannot resolve bar for changed paths");
    opts.log("recheck-bar", "bar-resolved", Date.now() - t0, {
      phase: "actual",
      repo: opts.repo,
      bar: resolved.bar,
      base_bar: resolved.baseBar,
      escalated: resolved.escalated,
      matched_paths: resolved.matchedPaths,
      path_count: gitRes.paths.length,
      base_sha: opts.baseSha,
      head_sha: opts.headSha,
    });
    logPayloadDiffers(opts.log, "recheck-bar", opts.repo, resolved.bar, opts.payloadBar);
    return {
      kind: "ok",
      bar: resolved.bar,
      baseBar: resolved.baseBar,
      escalated: resolved.escalated,
      matchedPaths: resolved.matchedPaths,
      pathCount: gitRes.paths.length,
      source: "git",
      detail: "",
    };
  })();
}

/** Resolves a PR's base bar and path-rule applicability for `merge-gate.ts`, verifying `projectPath`'s origin matches the PR's repo. */
export function resolvePrBar(opts: {
  prUrl: string;
  projectPath?: string;
  payloadBar?: unknown;
  run: BarCommandRunner;
  log: BarLogFn;
}): Promise<PrBarResult> {
  return (async () => {
    const fail = (kind: string, detail: string, repo = ""): PrBarResult => {
      opts.log("resolve-bar", kind === "config" ? "config-failed" : "bar-unknown", undefined, { detail: detail.slice(0, 240), repo });
      return { kind, bar: "", baseBar: "", repo, prRemote: "", localRemote: "", hasRules: false, escalated: false, matchedPaths: [], detail };
    };
    let bars;
    try {
      bars = loadBars();
    } catch (err) {
      return fail("config", String((err as Error).message ?? err));
    }
    const prRemote = remoteOfPrUrl(opts.prUrl);
    if (!prRemote) return fail("unknown", "the PR url is not a github.com or gitea pull request url");
    const repo = repoSlug(prRemote);
    const local = opts.projectPath?.trim() ?? "";
    if (!local) return fail("unknown", "projectPath is required", repo);
    const rem = await remoteOfRepo(local, opts.run);
    if (!rem.ok) return fail("unknown", `cannot read the origin remote of ${local} (${rem.detail})`, repo);
    if (repoSlug(rem.remote).toLowerCase() !== repo.toLowerCase()) {
      return fail("unknown", `${local} is ${repoSlug(rem.remote) || "another repo"}, not the PR's repo ${repo}`, repo);
    }
    const prFound = resolveBar(bars, prRemote);
    const localFound = resolveBar(bars, rem.remote);
    if (!prFound || !localFound) return fail("unknown", `no bar is known for ${repo}: add it to seats/bars.json`, repo);
    const baseBar: "personal" | "shared" = prFound === "shared" || localFound === "shared" ? "shared" : "personal";
    const hasRules = sharedPathPatterns(bars, prRemote).length > 0 || sharedPathPatterns(bars, rem.remote).length > 0;
    opts.log("resolve-bar", "bar-resolved", undefined, {
      repo, bar: baseBar, base_bar: baseBar, escalated: false, matched_paths: [], phase: "pr",
    });
    logPayloadDiffers(opts.log, "resolve-bar", repo, baseBar, opts.payloadBar);
    return { kind: "ok", bar: baseBar, baseBar, repo, prRemote, localRemote: rem.remote, hasRules, escalated: false, matchedPaths: [], detail: "" };
  })();
}

/** Rechecks a PR's actual changed files before merge in `merge-gate.ts`, failing closed on incomplete evidence, moved head, or unapproved scope escalation. */
export function recheckPrBar(opts: {
  prUrl: string;
  projectPath: string;
  prRemote: string;
  localRemote: string;
  repo: string;
  baseSha: string;
  headSha: string;
  recordBar: unknown;
  payloadBar?: unknown;
  run: BarCommandRunner;
  log: BarLogFn;
}): Promise<RecheckResult> {
  return (async () => {
    const fail = (kind: "incomplete" | "head-moved", source: string, detail: string): RecheckResult => {
      opts.log("recheck-bar", kind === "head-moved" ? "head-moved" : "bar-incomplete", undefined, {
        phase: "actual", repo: opts.repo, base_sha: opts.baseSha, head_sha: opts.headSha, source, detail: detail.slice(0, 240),
      });
      return { kind, bar: "", baseBar: "", escalated: false, matchedPaths: [], pathCount: 0, source, detail };
    };
    let bars;
    try {
      bars = loadBars();
    } catch (err) {
      return fail("incomplete", "config", String((err as Error).message ?? err).slice(0, 240));
    }
    const prRes = await readPrChangedPaths(opts.prUrl, opts.baseSha, opts.headSha, opts.projectPath, opts.run);
    if (!prRes.ok) return fail(prRes.kind === "head-moved" ? "head-moved" : "incomplete", prRes.source, prRes.detail);
    const rPr = resolveBarWithPaths(bars, opts.prRemote, prRes.paths);
    const rLoc = resolveBarWithPaths(bars, opts.localRemote, prRes.paths);
    if (!rPr || !rLoc || rPr.invalidPath !== null || rLoc.invalidPath !== null) return fail("incomplete", prRes.source, "cannot resolve bar for PR paths");
    const baseBar: "personal" | "shared" = rPr.baseBar === "shared" || rLoc.baseBar === "shared" ? "shared" : "personal";
    const matchedPaths = [...new Set([...rPr.matchedPaths, ...rLoc.matchedPaths])];
    const escalated = baseBar !== "shared" && matchedPaths.length > 0;
    const bar: "personal" | "shared" = baseBar === "shared" || escalated ? "shared" : "personal";
    const scopeEscalation = escalated && opts.recordBar !== "shared";
    opts.log("recheck-bar", "bar-resolved", undefined, {
      phase: "actual",
      repo: opts.repo,
      bar,
      base_bar: baseBar,
      escalated,
      matched_paths: matchedPaths,
      path_count: prRes.paths.length,
      base_sha: opts.baseSha,
      head_sha: opts.headSha,
      source: prRes.source,
      ...(scopeEscalation ? { scope_escalation: true } : {}),
    });
    logPayloadDiffers(opts.log, "recheck-bar", opts.repo, bar, opts.payloadBar);
    if (scopeEscalation) {
      return {
        kind: "scope-escalation",
        bar,
        baseBar,
        escalated: true,
        matchedPaths,
        pathCount: prRes.paths.length,
        source: prRes.source,
        detail: `PR touches protected path(s) (${matchedPaths.join(", ")}) requiring shared approval, but the change record bar is ${String(opts.recordBar ?? "unset")}`,
      };
    }
    return { kind: "ok", bar, baseBar, escalated, matchedPaths, pathCount: prRes.paths.length, source: prRes.source, detail: "" };
  })();
}

/** Returns the effective bar of a prior `change` run from its `workflows.jsonl` rows (latest `recheck-bar` if present, else `resolve-bar`). */
export function effectivePriorBar(rows: Array<Record<string, any>>, repo: string): string {
  const resolved = rows.find((r) => r.stage === "resolve-bar" && r.outcome === "bar-resolved");
  if (!resolved || resolved.repo !== repo) return "";
  let latestRecheck = "";
  for (const r of rows) {
    if (r.stage === "recheck-bar" && r.outcome === "bar-resolved" && r.repo === repo && (r.bar === "personal" || r.bar === "shared")) {
      latestRecheck = r.bar;
    }
  }
  return latestRecheck || String(resolved.bar ?? "");
}

/** Verifies a prior `change` run's history in `workflows.jsonl` for `load-prior-record` in `change.ts`. */
export function checkPriorRunHistory(opts: {
  logPath: string;
  name: string;
  repo: string;
  bar: string;
  head: string;
  priorReal: string;
  hasIntentFile: boolean;
  storedIntentSha: string;
}): { ok: true; priorBar: string; approvedBefore: boolean; approved: boolean } | { ok: false; outcome: string; detail: string } {
  const s = (v: unknown) => (typeof v === "string" ? v : "");
  let rows: Array<Record<string, any>>;
  try {
    rows = fs.readFileSync(opts.logPath, "utf8").split("\n").flatMap((l) => {
      try {
        const row = JSON.parse(l);
        return row && row.workflow === "change" && row.run === opts.name ? [row] : [];
      } catch {
        return [];
      }
    });
  } catch {
    return { ok: false, outcome: "execution-failure", detail: "could not read the prior run history from workflows.jsonl" };
  }
  const samePath = (p: string) => {
    try {
      return fs.realpathSync(p) === opts.priorReal;
    } catch {
      return false;
    }
  };
  const priorBar = effectivePriorBar(rows, opts.repo);
  if (!priorBar) return { ok: false, outcome: "adopt-failed", detail: `run ${opts.name} is not in this repo's history (no resolve-bar row for ${opts.repo})` };
  if (opts.bar === "shared" && priorBar !== "shared") {
    return { ok: false, outcome: "adopt-failed", detail: `run ${opts.name} ran on the ${priorBar} bar: a shared-bar adopt run does not inherit it` };
  }
  const wrote = rows.find((r) => r.stage === "change-record" && r.outcome === "written" && s(r.head).toLowerCase() === opts.head && samePath(s(r.path)));
  if (!wrote) return { ok: false, outcome: "adopt-failed", detail: `workflows.jsonl has no change-record row for run ${opts.name} at head ${opts.head.slice(0, 12)} that names priorRecord` };
  if (!rows.some((r) => r.stage === "end" && r.outcome === "completed")) return { ok: false, outcome: "adopt-failed", detail: `run ${opts.name} has no end row with outcome completed` };
  const approvedBefore = rows.some((r) => (r.stage === "plan-approval" || r.stage === "adopt-approval") && r.outcome === "approved") || wrote.intent_approved_by === "inherited-record";
  if (opts.bar === "shared" && !approvedBefore) return { ok: false, outcome: "adopt-failed", detail: `workflows.jsonl has no owner approval for run ${opts.name}` };
  let approved = false;
  if (opts.hasIntentFile) {
    approved = true;
  } else if (opts.storedIntentSha) {
    if (s(wrote.intent_sha) !== opts.storedIntentSha) {
      return { ok: false, outcome: "adopt-failed", detail: `the intent stored on priorRecord does not match the digest run ${opts.name} logged (the record was edited)` };
    }
    approved = true;
  }
  return { ok: true, priorBar, approvedBefore, approved };
}

/** Formats the owner approval prompt fields when a personal-started `change` run escalates into `shared_paths`. */
export function escalationPrompt(name: string, matchedPaths: readonly string[], url: string, localPath: string): {
  title: string;
  links?: Array<{ label: string; url: string }>;
  choices: Array<{ value: string; description: string }>;
} {
  const where = url ? `${url} (local copy: ${localPath})` : localPath;
  return {
    title: `Approve shared-bar scope escalation for "${name}"? Work touches protected path(s): ${matchedPaths.join(", ")}. Review: ${where}.`,
    ...(url ? { links: [{ label: "Plan review", url }] } : {}),
    choices: [
      { value: "approve", description: `Proceed to review and record under shared bar (${localPath})` },
      { value: "stop", description: "Stop the run" },
    ],
  };
}
