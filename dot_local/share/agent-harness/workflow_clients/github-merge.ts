// GitHub PR ref pin reads, merge-gate/passed status writes, head-pinned merge submission/reconciliation, and destination verification.
// Personal profile only. Uses only `export function` and `export type` so tests/t3-workflows/ts_loader.js loads it directly.
import * as timers from "node:timers/promises";
import { performance } from "node:perf_hooks";
import { parsePr, targetProblem } from "./github-checks.ts";

export type MergeRunner = (bin: string, args: string[], opts: { timeout: number; input?: string }) => Promise<{ code: number | null; stdout: string; stderr: string }>;
export type MergeDeps = { run: MergeRunner; log: (entry: Record<string, unknown>) => void; loggedStatusIds: () => Set<string>; submitMerge: (repo: string, number: string, method: string, head: string) => Promise<{ code: number | null; stdout: string; stderr: string }> };
export type PinSnapshot = { ok: boolean; branch: string; merge: string; head: string; base: string; state: string };

const TARGET_BRANCH = "main";
const STATUS_CONTEXT = "merge-gate/passed";
const sleep = (ms: number) => timers.setTimeout(ms);
const envMs = (name: string, fallback: number): number => {
  const n = Number(process.env[name]);
  return process.env[name] !== undefined && Number.isFinite(n) && n >= 0 ? n : fallback;
};

/** A commit id: 40 lower-case hex digits. */
export function isSha40(s: string): boolean {
  return /^[0-9a-f]{40}$/.test(s);
}

/** Runs `gh` and parses its stdout as JSON, returning null on non-zero exit or invalid JSON. */
export function ghJson(run: MergeRunner, args: string[], timeout = 30_000): Promise<any | null> {
  return run("gh", args, { timeout }).then((res) => {
    if (res.code !== 0) return null;
    try { return JSON.parse(res.stdout); } catch { return null; }
  });
}

/** What GitHub's merge endpoint said, read from its text (stdout holds the JSON body, stderr the `gh:` line with the HTTP code): a merged PR, a base that moved (retry), a head that moved, or any other refusal. */
export function classifyMerge(res: { code: number | null; stdout: string; stderr: string }): { kind: "merged" | "base-moved" | "head-moved" | "failed"; detail: string } {
  const text = `${res.stdout}\n${res.stderr}`;
  if (res.code === 0) {
    try {
      if (JSON.parse(res.stdout)?.merged === true) return { kind: "merged", detail: "merged" };
    } catch {
      // not JSON: fall through to the text
    }
  }
  if (/base branch was modified/i.test(text)) return { kind: "base-moved", detail: "base branch was modified" };
  if (/head branch was modified/i.test(text)) return { kind: "head-moved", detail: "head branch was modified" };
  const said = text.replace(/\s+/g, " ").trim().slice(0, 200);
  return { kind: "failed", detail: res.code === 0 ? `merge not confirmed: ${said}` : `merge refused: ${said || `exit ${res.code}`}` };
}

function baseProblem(current: string, reviewed: string | undefined) {
  if (typeof reviewed !== "string" || !isSha40(reviewed.toLowerCase())) return { kind: "change-record", detail: "missing reviewed base" };
  if (typeof current !== "string" || !isSha40(current.toLowerCase())) return { kind: "execution-failure", detail: "PR base unreadable" };
  if (current.toLowerCase() !== reviewed.toLowerCase()) return { kind: "base-moved", detail: "base moved since the record" };
  return null;
}

/** Validates a fresh pin snapshot against the expected target branch, head, state, and reviewed base tip. */
export function pinProblem(now: PinSnapshot, head: string, base: string | undefined, unreadable: string, headMsg: string, closedMsg: string, allowMerged = false) {
  if (!now.ok) return { kind: "execution-failure", detail: unreadable };
  const target = targetProblem(now.branch);
  if (target) return target;
  if (now.head.toLowerCase() !== head.toLowerCase()) return { kind: "head-moved", detail: headMsg };
  if (now.state === "MERGED" && allowMerged) return null;
  if (now.state !== "OPEN") return { kind: "pr-closed", detail: closedMsg };
  return baseProblem(now.base, base);
}

function graphSha(value: unknown): string {
  if (typeof value !== "string" || !isSha40(value.toLowerCase())) throw new Error("unreadable graph id");
  return value.toLowerCase();
}

// Every merge needs both the reviewed graph and a branch that contains it. An unreadable response is distinct from a graph that disagrees.
async function verifyDestination(run: MergeRunner, repo: string, branch: string, method: string, oid: string, base: string, head: string, tree: string): Promise<boolean> {
  if (!isSha40(oid)) throw new Error("unreadable merge commit");
  if (![base, head, tree].every(isSha40)) return false;
  if (branch !== TARGET_BRANCH) return false;
  const deadline = performance.now() + 300_000;
  const remainingTimeout = () => {
    const remaining = Math.floor(deadline - performance.now());
    if (remaining <= 0) throw new Error("destination verification timed out");
    return Math.min(remaining, 30_000);
  };
  const refPath = "git/ref/heads/" + TARGET_BRANCH;
  const read = async (path: string) => {
    const res = await run("gh", ["api", `repos/${repo}/${path}`], { timeout: remainingTimeout() });
    // GitHub may conceal an inaccessible ref behind a 404. Either way the ref cannot establish that this commit landed on main.
    if (res.code !== 0 && path === refPath && res.stderr.includes("(HTTP 404)")) return null;
    if (res.code !== 0) throw new Error("destination read failed");
    const value = JSON.parse(res.stdout);
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("unreadable response");
    return value;
  };
  const ref = await read(refPath);
  if (!ref) return false;
  if (typeof ref.ref !== "string" || typeof ref.object?.type !== "string") throw new Error("unreadable ref");
  if (ref.ref !== "refs/heads/" + TARGET_BRANCH || ref.object.type !== "commit") return false;
  const tip = graphSha(ref.object.sha);
  if (tip !== oid) {
    const relation = await read(`compare/${oid}...${tip}`);
    if (!["ahead", "behind", "identical", "diverged"].includes(relation.status)) throw new Error("unreadable comparison");
    if (relation.status !== "ahead" || graphSha(relation.base_commit?.sha) !== oid
        || graphSha(relation.merge_base_commit?.sha) !== oid) return false;
  }
  const result = await read("commits/" + oid);
  if (graphSha(result.sha) !== oid || graphSha(result.commit?.tree?.sha) !== tree) return false;
  if (!Array.isArray(result.parents)) throw new Error("unreadable parents");
  const parents = result.parents.map((p: any) => graphSha(p?.sha));
  if (method === "merge") return parents.length === 2 && parents[0] === base && parents[1] === head;
  if (method === "squash") return parents.length === 1 && parents[0] === base;
  if (method !== "rebase" || parents.length !== 1) return false;

  // The unpaginated comparison has at most 250 commits. Never accept a truncated range or a commit without a stable patch id.
  const chain = async (tip: string) => {
    const comparison = await read(`compare/${base}...${tip}`);
    const commits = comparison.commits;
    if (!Array.isArray(commits) || !Number.isSafeInteger(comparison.total_commits) || comparison.total_commits < 0
        || !Number.isSafeInteger(comparison.ahead_by) || comparison.ahead_by < 0) throw new Error("unreadable comparison");
    if (graphSha(comparison.merge_base_commit?.sha) !== base || !commits.length
        || commits.length !== comparison.total_commits || commits.length !== comparison.ahead_by) return null;
    let previous = base;
    const range = [];
    for (const commit of commits) {
      if (!Array.isArray(commit.parents)) throw new Error("unreadable parents");
      if (commit.parents.length !== 1 || graphSha(commit.parents[0]?.sha) !== previous) return null;
      const sha = graphSha(commit.sha);
      range.push({ sha, tree: graphSha(commit.commit?.tree?.sha), parent: previous });
      previous = sha;
    }
    return previous === tip ? range : null;
  };
  const patchId = async (sha: string) => {
    const diff = await run("gh", ["api", "-H", "Accept: application/vnd.github.diff", `repos/${repo}/commits/${sha}`], { timeout: remainingTimeout() });
    if (diff.code !== 0) throw new Error("commit diff unreadable");
    if (!diff.stdout.trim()) return null;
    const id = await run("git", ["patch-id", "--stable"], { timeout: remainingTimeout(), input: diff.stdout });
    if (id.code !== 0) throw new Error("patch id command failed");
    const output = id.stdout.trim();
    if (!output) return null;
    const match = /^([0-9a-f]{40}) [0-9a-f]{40}$/i.exec(output);
    if (!match) throw new Error("unreadable patch id");
    return match[1].toLowerCase();
  };
  const original = await chain(head);
  const landed = await chain(oid);
  if (!original || !landed || original.length !== landed.length || landed.at(-1)?.parent !== parents[0]) return false;
  for (const [i, commit] of original.entries()) {
    if (commit.tree !== landed[i].tree) return false;
    const expected = await patchId(commit.sha);
    if (!expected || expected !== await patchId(landed[i].sha)) return false;
  }
  return true;
}

/** Creates a GitHub merge client bound to injected command, logging, and head-pinned merge submission ports. */
export function makeMergeClient(deps: MergeDeps) {
  /** Live commit SHA of `branch` from GitHub refs, or "". */
  async function readBaseTip(prUrl: string, branch: string): Promise<string> {
    const pr = parsePr(prUrl);
    if (!pr || !branch) return "";
    const j = await ghJson(deps.run, ["api", `repos/${pr.owner}/${pr.repo}/git/ref/heads/${branch}`], 15_000);
    const sha = typeof j?.object?.sha === "string" ? j.object.sha.toLowerCase() : "";
    return j?.ref === `refs/heads/${branch}` && j?.object?.type === "commit" && isSha40(sha) ? sha : "";
  }

  /** The PR's head and live base tips, source kind, source repository and changed-file count; null when GitHub fails. */
  async function readPrSources(prUrl: string): Promise<{ head: string; base: string; cross: boolean | null; headRepo: string; changedFiles: number } | null> {
    const j = await ghJson(deps.run, ["pr", "view", prUrl, "--json", "headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner,changedFiles"], 15_000);
    if (!j || typeof j !== "object") return null;
    const owner = j.headRepositoryOwner?.login;
    const name = j.headRepository?.name;
    return {
      head: String(j.headRefOid ?? "").toLowerCase(),
      base: await readBaseTip(prUrl, String(j.baseRefName ?? "")),
      cross: typeof j.isCrossRepository === "boolean" ? j.isCrossRepository : null,
      headRepo: typeof owner === "string" && typeof name === "string" ? `${owner}/${name}`.toLowerCase() : "",
      changedFiles: Number.isInteger(j.changedFiles) ? j.changedFiles : -1,
    };
  }

  /** Read head, state, and live base tip. Failure statuses can still post on a known head if base is unavailable. */
  async function readPins(prUrl: string): Promise<PinSnapshot> {
    const j = await ghJson(deps.run, ["pr", "view", prUrl, "--json", "headRefOid,baseRefName,state,mergeCommit"]);
    if (!j || typeof j !== "object") return { ok: false, branch: "", merge: "", head: "", base: "", state: "" };
    const ok = typeof j.headRefOid === "string" && isSha40(j.headRefOid.toLowerCase()) && ["OPEN", "CLOSED", "MERGED"].includes(j.state);
    const branch = typeof j.baseRefName === "string" ? j.baseRefName : "";
    return { ok, branch, merge: typeof j.mergeCommit?.oid === "string" ? j.mergeCommit.oid.toLowerCase() : "", head: String(j.headRefOid ?? ""),
      base: ok && j.state === "OPEN" ? await readBaseTip(prUrl, branch) : "", state: String(j.state ?? "") };
  }

  /** Posts `merge-gate/passed` on the PR's current head after re-reading head and state, logging any foreign `merge-gate/*` statuses. */
  async function postGateStatus(prUrl: string, state: "success" | "failure", description: string, expectHead?: string, expectBase?: string) {
    const finish = (out: { posted: boolean; detail: string; head: string; kind?: string }) => {
      deps.log({ action: "status", prUrl, state, posted: out.posted, detail: out.detail });
      return out;
    };
    const pr = parsePr(prUrl);
    if (!pr) return finish({ posted: false, detail: "pr url not understood", head: "" });
    const now = await readPins(prUrl);
    if (!now.ok) return finish({ posted: false, kind: "execution-failure", detail: "PR head or state unreadable", head: "" });
    const target = targetProblem(now.branch);
    // A retargeted PR can still carry an earlier pass on this head. Revoke it on the open PR and name the branch from this fresh read.
    if (target && (state === "success" || target.kind !== "wrong-target")) return finish({ posted: false, ...target, head: now.head });
    if (now.state !== "OPEN") return finish({ posted: false, kind: "pr-closed", detail: `state=${now.state}`, head: now.head });
    if (expectHead && now.head.toLowerCase() !== expectHead.toLowerCase()) return finish({ posted: false, kind: "head-moved", detail: "head moved since the record", head: now.head });
    if (state === "success") {
      const problem = baseProblem(now.base, expectBase);
      if (problem) return finish({ posted: false, ...problem, head: now.head });
    }
    const base = `repos/${pr.owner}/${pr.repo}`;
    const statuses = await ghJson(deps.run, ["api", `${base}/commits/${now.head}/statuses?per_page=100`]);
    if (Array.isArray(statuses)) {
      const own = deps.loggedStatusIds();
      for (const s of statuses as Array<Record<string, any>>) {
        if (String(s?.context ?? "").startsWith("merge-gate/") && !own.has(String(s.id))) {
          deps.log({ action: "foreign-status", prUrl, sha: now.head, id: s.id, context: s.context, state: s.state, creator: s.creator?.login ?? "?" });
        }
      }
    } else {
      deps.log({ action: "status-list-failed", prUrl, sha: now.head });
    }
    // GitHub rejects a description over 140 characters or with a line break.
    const flat = (target?.detail ?? description).replace(/\s+/g, " ").trim().slice(0, 140);
    const posted = await deps.run(
      "gh",
      ["api", "-X", "POST", `${base}/statuses/${now.head}`, "-f", `state=${state}`, "-f", `context=${STATUS_CONTEXT}`, "-f", `description=${flat}`, "-f", `target_url=${prUrl}`],
      { timeout: 30_000 },
    );
    if (posted.code !== 0) return finish({ posted: false, detail: "status post failed", head: now.head });
    try {
      deps.log({ action: "status-posted", prUrl, sha: now.head, id: JSON.parse(posted.stdout).id, state, context: STATUS_CONTEXT });
    } catch {
      deps.log({ action: "status-posted", prUrl, sha: now.head, state, context: STATUS_CONTEXT, detail: "no id in the answer" });
    }
    return finish({ posted: true, detail: "posted", head: now.head });
  }

  /** Re-reads pins before every attempt and retry, submits via `deps.submitMerge`, and verifies destination history on success or lost response. */
  async function mergePr(prUrl: string, method: string, head: string, base: string, tree: string): Promise<{ ok: boolean; kind: string; detail: string }> {
    const pr = parsePr(prUrl);
    if (!pr) return { ok: false, kind: "failed", detail: "pr url not understood" };
    const reconcile = async ({ merge, branch }: { merge: string; branch: string }, requests: number) => {
      const log = { action: "merge-readback", prUrl, requests, method, head, base, branch, destination: merge };
      let ok: boolean;
      try {
        ok = await verifyDestination(deps.run, `${pr.owner}/${pr.repo}`, branch, method, merge, base.toLowerCase(), head.toLowerCase(), tree.toLowerCase());
      } catch {
        deps.log({ ...log, outcome: "execution-failure" });
        return { ok: false, kind: "execution-failure", detail: "could not read the destination branch or commit history" };
      }
      deps.log({ ...log, outcome: ok ? "verified" : "merge-unverified" });
      return ok ? { ok, kind: "merged", detail: "destination commit verified" }
        : { ok, kind: "merge-unverified", detail: "the destination branch or commit history does not establish the reviewed merge" };
    };
    const attempts = Math.max(1, Math.floor(envMs("MERGE_GATE_MERGE_ATTEMPTS", 3)));
    const pause = envMs("MERGE_GATE_MERGE_RETRY_MS", 5_000);
    let last: { kind: string; detail: string } = { kind: "failed", detail: "no attempt" };
    for (let i = 1; i <= attempts; i++) {
      const current = await readPins(prUrl);
      const pre = pinProblem(current, head, base, "PR head or state unreadable", "head moved after the pass", "the PR closed before merge", true);
      if (pre) return { ok: false, ...pre };
      if (current.state === "MERGED") return reconcile(current, i - 1);
      deps.log({ action: "merge-request", prUrl, method, head, base, attempt: i });
      const res = await deps.submitMerge(`${pr.owner}/${pr.repo}`, pr.number, method, head);
      const got = classifyMerge(res);
      if (got.kind === "merged") {
        // The PUT pins only the head. Check the returned commit independently even on a 200. A stale parent cannot be repaired with another PUT.
        const sha = JSON.parse(res.stdout).sha;
        return reconcile({ branch: current.branch, merge: typeof sha === "string" ? sha.toLowerCase() : "" }, i);
      }
      last = got;
      // An error or a timeout may still have merged: the PR is read again, and counts as merged only on the head the record covers.
      if (got.kind !== "head-moved") {
        const now = await readPins(prUrl);
        const post = pinProblem(now, head, base, `${last.detail}. Could not reconcile the merge response`, "head changed during merge", "the PR closed during merge", true);
        if (post) return { ok: false, ...post };
        if (now.state === "MERGED") return reconcile(now, i);
      }
      if (got.kind !== "base-moved") break;
      if (i < attempts) {
        deps.log({ action: "merge-retry", prUrl, attempt: i, of: attempts, detail: got.detail });
        await sleep(pause);
      }
    }
    if (last.kind === "base-moved") return { ok: false, kind: "merge-race-exhausted", detail: `the base branch moved on every one of ${attempts} tries: ${last.detail}` };
    return { ok: false, kind: last.kind, detail: last.detail };
  }

  return { readPrSources, readPins, pinProblem, postGateStatus, mergePr };
}
