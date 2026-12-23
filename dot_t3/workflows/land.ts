// Manual T3 workflow. Everything up to the merge is one step that does its work only once. The steps after it are journaled.
// It checks that the review is complete for the exact head. It never judges what the reviewers said.
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { appendAction } from "../../.local/share/agent-harness/change/actionlog.ts";
import { answered, reservedQuestion } from "../../.local/share/agent-harness/change/intent.ts";
import { overrideTarget, receipt } from "../../.local/share/agent-harness/change/override.ts";
import { fitsKey, fitsQuestion, leftOpen, markQuestion, openReasons, shownDoubts, withMark } from "../../.local/share/agent-harness/change/review.ts";
import { loadSeatModels } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { endNoticeOnce, readThreadId, safeWorkflowRow, sendToThread } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { ensureIssue, savedIssue, writesIssue } from "../../.local/share/agent-harness/workflow_clients/change-issue.ts";
import { actionLines, causedBy, field, landIo, logEscape, logged, readRecord, sha, steps } from "../../.local/share/agent-harness/workflow_clients/land-io.ts";
import type { Loaded, Pin } from "../../.local/share/agent-harness/workflow_clients/land-io.ts";
import { makePlaneClient, planeItemBin } from "../../.local/share/agent-harness/workflow_clients/plane-item.ts";

const { workflow, step } = T3;
type Payload = {
  repo: string; project: string; projectPath: string; prs: number[]; heads: string[]; override: string; change_id: string;
  notifyThreadId?: string;
};
type Protection = { names: string[]; strict: boolean } | null;
type Combined = { base: string; head: string; tree: string };
type Question = { key: string; decision: string };
type Override = ReturnType<typeof overrideTarget> | null;
const unanswered = (reason: string) => reason.includes("Await owner decision ");
// What the steps after the merge need of a PR, as it was when the merge was sent.
const noteOf = (repo: string, { pr, head, title, branch, body }: Pin) => ({ pr, head, title, plane: field(body, "Plane"),
  left: /^Remaining: *(\S.*)$/m.exec(body)?.[1].trim() ?? "", caused: causedBy({ title, branch, body }, repo),
  intent: field(body, "Intent"), older: /^(?:Closes|Refs) (#\d+)\s*$/.exec(body.split("\n", 1)[0])?.[1] ?? "" });

function clients(p: Payload) {
  const io = landIo(p);
  const { home, harness, run, git, api, evidence, current, pin } = io;
  const gh = (...args: string[]) => run("gh", [...args, "--repo", p.repo]).then(s => s.trim());
  // The answer goes to the thread that started land. Without one the Coordinator gets it.
  const starter = readThreadId(p.notifyThreadId);
  const openCard = async (request: Question & object): Promise<string> => {
    const started = JSON.parse(await run("t3", ["workflow", "start", "decision", "--key", request.key,
      "--json", "--input", JSON.stringify({ ...request, ...(starter.source === "payload" ? { replyThreadId: starter.threadId } : {}) })]));
    const id = started.runId ?? started.id ?? started.run?.runId;
    if (!id) throw Error("Could not open the owner decision " + request.key);
    return id;
  };
  // With `read`, the card may be worded another way, as long as the owner read each of these texts on it.
  const approved = async (id: string, request: Question, read?: string[]) => {
    const card = await evidence("card", id).catch(() => { throw Error("Await owner decision " + id + ", then retry land"); });
    answered(card, id, request.key, "approve");
    if (read ? !read.every(text => card.decision.includes(text)) : card.decision !== request.decision) throw Error("Owner decision " + id + " does not match this request");
  };
  // An override wins over a missing answer and over an earlier "no". Only a "no" after it, or without a time, stops the merge.
  const laterNo = async (key: string, override: NonNullable<Override>) => {
    const card = await evidence("answer", key);
    if (card && card.choice !== "approve" && !(Date.parse(card.answeredAt) < Date.parse(override.answeredAt!))) answered(card, card.id, card.key, "approve");
  };
  const comments = async (pr: number) => {
    const target = p.repo + "#" + pr;
    const from = p.repo.split("/")[0];
    try { await run(path.join(home, ".local/bin/comment-sync"), ["check", "--pr", target, "--from", from]); }
    catch { throw Error("The owner's comments are open or could not be read. Run comment-sync check --pr " + target + " --from " + from +
      ", reply, then run comment-sync ack --pr " + target + ". Resolve any thread it names."); }
  };
  // Every reason the review does not allow this merge. With an override that is only the owner's later "no", and no card is opened.
  const reviewOpen = async (item: Loaded, override: Override): Promise<string[]> => {
    const record = readRecord(p.repo, item.pr);
    const reasons = override ? [] : openReasons(record, item.head, item.intent.sha256, loadSeatModels().reviewers);
    if (!record) return reasons;
    for (const [id, mark] of Object.entries(record.marks)) if ((mark.card || override) && mark.mark !== "fixed") {
      // The key ends with the time of the mark. Without it, it finds the answer given before the lead marked it again.
      await (override ? laterNo(markQuestion(record, id, { ...mark, at: "" }).key, override) : approved(mark.card, markQuestion(record, id, mark))).catch(error => reasons.push(id + ": " + error.message));
    }
    // The lead settles the doubt of one reviewer, and every doubt on personal work.
    const request = item.bar === "shared" && fitsQuestion(record);
    if (request && reasons.every(unanswered)) {
      await (override ? laterNo(fitsKey(record), override) : approved(await openCard(request), request, shownDoubts(record).map(item => item.breaks.replace(/\s+/g, " ")))).catch(error => reasons.push("reviewers said it does not fit what the owner approved. " + error.message));
    }
    return reasons;
  };
  // Owner comments, approval and review. Checked before the tests and again just before the merge.
  const admit = async (pins: Pin[], base: string, override: Override): Promise<Loaded[]> => {
    for (const item of pins) await comments(item.pr);
    const loaded = await Promise.all(pins.map(item => io.load(item, base)));
    // A card without an answer does not stop the try, so that it opens every card. A "no" does.
    const waiting: string[] = [];
    for (const { intent, pr, head } of loaded) {
      const request = reservedQuestion(intent, pr, head);
      if (request) await approved(await openCard(request), request).catch(error => {
        if (!unanswered(error.message)) throw error;
        waiting.push("#" + pr + ": " + error.message + ".");
      });
    }
    const open: string[] = [];
    for (const item of loaded) {
      const reasons = await reviewOpen(item, override);
      if (reasons.length) open.push("#" + item.pr + ": " + reasons.join("; "));
    }
    if (open.length) waiting.push((override ? "The override does not answer this. " : "The review is not complete. ") + open.join(". ") + ". See change settle <pr>, or run change review <pr>.");
    if (waiting.length) throw Error(waiting.join(" "));
    return loaded;
  };
  const protection = async (personal: boolean): Promise<Protection> => {
    if (p.repo.toLowerCase() === "cartwmic/dotfiles") return { names: ["ci-ok"], strict: true };
    const endpoint = "repos/" + p.repo + "/branches/main/protection/required_status_checks";
    const response = await run("gh", ["api", endpoint], "", personal ? "protection" : undefined);
    const required = JSON.parse(response);
    if (personal && required === null) return null;
    const names: string[] = required.contexts.filter((name: string) => name !== "land/reviewed");
    if (!names.length) throw Error("Configure required full CI on main before landing");
    return { names, strict: required.strict === true };
  };
  const checkRuns = async (head: string) => {
    const pages = await api("commits/" + head + "/check-runs?filter=latest&per_page=100", "--paginate", "--slurp");
    return pages.flatMap((page: any) => page.check_runs);
  };
  const hasActiveWorkflows = async () => {
    const endpoint = "repos/" + p.repo + "/actions/workflows?per_page=100";
    const pages = JSON.parse(await run("gh", ["api", endpoint, "--paginate", "--slurp"], "", "workflows"));
    return pages !== null && pages.some((page: any) => page.workflows.some((w: any) => w.state === "active"));
  };
  const signals = async (head: string, runs: any[]) => {
    const results: { name: string; state: string; optional?: boolean }[] = [];
    for (const check of runs) {
      if (check.name === "land/reviewed") continue;
      if (check.head_sha !== head) throw Error("Unexpected check head");
      const state = check.status === "completed" ? check.conclusion : "pending";
      results.push({ name: "check " + check.name, state, optional: state === "neutral" || state === "skipped" });
    }
    // Statuses arrive newest first. A later success supersedes an earlier failure.
    const pages = await api("commits/" + head + "/statuses?per_page=100", "--paginate", "--slurp");
    const seen = new Set(["land/reviewed"]);
    for (const status of pages.flat()) {
      if (seen.has(status.context)) continue;
      seen.add(status.context);
      results.push({ name: "commit status " + status.context, state: status.state });
    }
    return results;
  };
  const ci = async (target: Pin, required: Protection, pins: Pin[]) => {
    const deadline = Date.now() + (Number(process.env.MERGE_GATE_WAIT_MS) || 30 * 60_000);
    const poll = Number(process.env.MERGE_GATE_POLL_MS) || 15_000;
    // A new integration head can look green before any jobs have registered.
    // Only the names carry over from the source PRs, never their results.
    const integration = !required && !pins.some(pin => pin.pr === target.pr);
    let activeWorkflows: boolean | undefined;
    const expected = new Set<string>();
    if (integration) {
      for (const pin of pins) {
        for (const signal of await signals(pin.head, await checkRuns(pin.head))) if (!signal.optional) expected.add(signal.name);
      }
    }
    for (;;) {
      const runs = await checkRuns(target.head);
      const pending: string[] = [];
      if (!required) {
        const missing = new Set(expected);
        const results = await signals(target.head, runs);
        for (const { name, state, optional } of results) {
          missing.delete(name);
          if (optional && !expected.has(name)) continue;
          if (state === "pending") pending.push(name);
          else if (state !== "success") throw Error("Failed " + name);
        }
        pending.push(...missing);
        if (integration && !results.length && !expected.size) pending.push("integration CI");
        if (!integration && !results.length) {
          activeWorkflows ??= await hasActiveWorkflows();
          if (activeWorkflows) pending.push("GitHub Actions checks");
        }
      }
      for (const name of required?.names ?? []) {
        const matches = runs.filter((c: any) => c.name === name && c.app?.slug === "github-actions");
        const check = matches[0];
        if (matches.length > 1 || (check && check.head_sha !== target.head)) {
          throw Error("Ambiguous GitHub Actions " + name + " on " + target.head);
        }
        if (!check || check.status !== "completed") pending.push(name);
        else if (check.conclusion !== "success") throw Error("Require successful GitHub Actions " + name + " on " + target.head);
      }
      if (!pending.length) return;
      if (Date.now() >= deadline) throw Error("Timed out waiting for " + pending.join(", ") + " on " + target.head);
      await timers.setTimeout(poll);
    }
  };
  const compose = async (pins: Pin[], required: Protection, overrideBase?: string): Promise<Combined> => {
    const base = await current();
    await git("fetch", "--no-tags", "origin", base);
    if (overrideBase && (overrideBase !== base || pins.length !== 1 ||
        await git("merge-base", base, pins[0].head) !== base)) {
      throw Error("Override requires the approved head on current main. Rebase and obtain a new decision.");
    }
    let head = base;
    for (const item of pins) {
      const fork = sha(await git("merge-base", head, item.head));
      if (fork === item.head) throw Error("PR already included in the combined tree");
      if (fork === head) head = item.head;
      else {
        const tree = sha(await git("merge-tree", "--write-tree", head, item.head));
        head = sha(await git("commit-tree", tree, "-p", head, "-p", item.head, "-m", "Compose #" + item.pr));
      }
    }
    const tree = sha(await git("rev-parse", head + "^{tree}"));
    if (required?.strict === false && pins.length === 1 && head === pins[0].head) {
      if (overrideBase) throw Error("Non-strict protection requires integration. An override cannot authorize a new head.");
      head = sha(await git("commit-tree", tree, "-p", base, "-p", head, "-m", "Compose #" + pins[0].pr));
    }
    return { base, head, tree };
  };
  const remote = "https://github.com/" + p.repo + ".git";
  const cleanup = async (runId: string, tested?: string) => {
    const ref = "refs/heads/land/" + runId;
    const head = tested ?? (await git("ls-remote", remote, ref)).split("\t")[0];
    if (!head) return;
    // Delete only the temporary ref we pushed. A moved ref belongs to someone else.
    await git("push", "--force-with-lease=" + ref + ":" + head, remote, ":" + ref);
  };
  const integrate = async (combined: Combined, pins: Pin[], runId: string) => {
    if (pins.length === 1 && pins[0].head === combined.head) return pins[0];
    // No checkout or update to any builder branch. Only already-published PR
    // commits and main enter this temporary integration ref.
    const branch = "land/" + runId;
    const privateRef = "refs/" + branch;
    await git("update-ref", privateRef, combined.head);
    try {
      await git("push", remote, privateRef + ":refs/heads/" + branch);
    } finally {
      await git("update-ref", "-d", privateRef, combined.head);
    }
    const body = pins.map(item => "Integrates #" + item.pr + " at " + item.head).join("\n") +
      "\n\n" + [...new Set(pins.map(item => "Plane: " + field(item.body, "Plane")))].join("\n");
    const url = await gh("pr", "create", "--base", "main", "--head", branch, "--title", "Land " +
      pins.map(item => "#" + item.pr).join(", "), "--body", body);
    const number = Number(url.match(/\/pull\/(\d+)$/)?.[1]);
    if (!number) throw Error("Could not identify integration PR");
    const target = await pin(number);
    if (target.head !== combined.head) throw Error("Integration head changed");
    return target;
  };
  const premerge = async (target: Pin, combined: Combined, pins: Pin[], override: Override, personal: boolean, required: Protection) => {
    const all = [...pins, ...(pins.some(item => item.pr === target.pr) ? [] : [target])];
    for (const { pr } of all) {
      await run(path.join(home, ".local/bin/public-text-check"), ["--repo", p.repo, "--pr", String(pr), "--caller", "land"]);
      await run("python3", ["-IB", path.join(harness, "hooks/pr_plane_key.py"), "gate", p.repo, String(pr)])
        .catch(() => { throw Error("Plane check failed for #" + pr + ". Check the work item and Plane access."); });
    }
    const latest = await protection(personal);
    if (latest?.strict !== required?.strict || JSON.stringify(latest?.names) !== JSON.stringify(required?.names)) {
      throw Error("Main protection changed. Restart land to compose and test again.");
    }
    if (all.length > pins.length) await comments(target.pr);
    await admit(pins, combined.base, override);
    for (const before of all) {
      const after = await pin(before.pr);
      if (before.head !== after.head || before.body !== after.body || before.title !== after.title) throw Error("PR changed. Restart land " + before.pr);
    }
  };
  const merge = async (target: Pin, combined: Combined, pins: Pin[], override: Override, hold: (sending: object) => Promise<void>) => {
    if (override && (p.repo !== override.repo || target.pr !== override.pr || target.head !== override.head)) {
      throw Error("Override does not authorize this merge target");
    }
    // The owner may have written, or taken the override back, since `premerge`. Nothing slower comes after this.
    for (const { pr } of new Set([...pins, target])) await comments(pr);
    if (override) overrideTarget(await evidence("card", override.card), override.card);
    if (await current() !== combined.base) throw Error("main moved. Restart land to compose and test again.");
    await hold({ ...combined, pr: target.pr, pins: pins.map(item => noteOf(p.repo, item)), override });
    let failed: Error | undefined;
    await gh("pr", "merge", String(target.pr), "--match-head-commit", target.head,
      pins.length > 1 || target.pr !== pins[0].pr ? "--merge" : "--squash", ...(override ? ["--admin"] : [])).catch(error => { failed = error; });
    // gh can fail after GitHub merged.
    return confirm(target, combined).catch(error => { throw failed ?? error; });
  };
  const confirm = async (target: { pr: number; head: string }, combined: Combined): Promise<string> => {
    // GitHub can acknowledge the merge before the PR read model catches up.
    // Repeat only the read. Never retry the merge or accept a different head.
    const deadline = Date.now() + (Number(process.env.MERGE_GATE_READBACK_MS) || 25_000);
    const poll = Number(process.env.MERGE_GATE_MERGE_RETRY_MS ?? 1000);
    for (;;) {
      const merged = await api("pulls/" + target.pr).catch(() => null);
      if (merged && merged.head.sha !== target.head) throw Error("Pinned merge could not be verified");
      const commit = merged?.merged === true && merged.merge_commit_sha && await api("commits/" + sha(merged.merge_commit_sha)).catch(() => null);
      if (commit) {
        if (commit.sha === merged.merge_commit_sha && commit.parents?.[0]?.sha === combined.base && commit.commit?.tree?.sha === combined.tree) return commit.sha;
        const key = "land-fix-" + merged.merge_commit_sha;
        const decision = "Fix forward " + p.repo + "@" + merged.merge_commit_sha + "? Expected parent " + combined.base +
          " and tree " + combined.tree + ". Read back " + commit.parents?.[0]?.sha + " and " + commit.commit?.tree?.sha;
        await openCard({ key, decision, recommendation: "Inspect the mismatch and fix forward immediately.", choices: ["fix-forward", "hold"], urgent: true } as Question);
        throw Error("Merge readback mismatch. Fix-forward card " + key);
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw Error("Pinned merge could not be verified before timeout. It is not known whether it merged");
      if (poll > 0) await timers.setTimeout(Math.min(poll, remaining));
    }
  };
  return { ...io, gh, admit, protection, ci, compose, integrate, cleanup, premerge, merge, confirm };
}

// `told` says that everyone who had to hear of the merge has the message.
export type MergeLookup = { status: "merged" | "unmerged" | "unknown"; detail?: string; told?: boolean };

export function mergeStatusFromLines(lines: string[], runId: string): MergeLookup {
  let corrupt = false, merged = false, sent = false;
  const done = new Set<unknown>();
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i];
    if (!line || !line.includes(runId)) continue;
    let parsed: unknown;
    try { parsed = JSON.parse(line); } catch {
      corrupt = true;
      continue;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      corrupt = true;
      continue;
    }
    const row = parsed as Record<string, unknown>;
    if (row.run !== runId) continue;
    sent ||= row.outcome === "sending";
    if (row.outcome === "ok") done.add(row.step);
    const validSha = typeof row.merge_sha === "string" && /^[a-f0-9]{40}$/.test(row.merge_sha);
    if (row.action === "land" && row.stage === "merge" && row.outcome === "ok" && row.step === "merge") {
      merged = true;
    }
    if (row.action === "land" && row.stage === "result" && row.outcome === "merged" && validSha) {
      merged = true;
    }
    if (row.action === "owner-override" && row.stage === "result" && row.outcome === "approved" && validSha) {
      merged = true;
    }
  }
  // A run from before the message went to the Coordinator told Main everything, in one step.
  const told = done.has("tell-main") || done.has("tell-coordinator") && done.has("tell-main-serious");
  if (merged) return { status: "merged", told };
  return corrupt || sent ? { status: "unknown", detail: corrupt ? "corrupt-action-log-line" : "the merge was sent" } : { status: "unmerged" };
}

// This run and every other one started for any of these PRs. The launcher logs each start, so a run T3
// cancelled or failed counts too.
export function attemptsFrom(lines: string[], repo: string, prs: number[], runId: string): number {
  return 1 + lines.filter(line => {
    if (!line.includes('"change-land"')) return false;
    let row;
    try { row = JSON.parse(line); } catch { return false; }
    return row.action === "change-land" && row.outcome === "ok" && row.run !== runId && row.repo === repo && row.prs.some((n: string) => prs.includes(Number(n)));
  }).length;
}

function mergeStatusForRun(runId: string | undefined): MergeLookup {
  if (!runId) return { status: "unmerged" };
  let lines: string[];
  try {
    lines = actionLines();
  } catch (err) {
    return { status: "unknown", detail: "read-error:" + ((err as NodeJS.ErrnoException)?.code || "unknown") };
  }
  return mergeStatusFromLines(lines, runId);
}
async function notifyNonMerge(p: Payload, runId: string | undefined, outcome: string, detail: string) {
  const mergeState = mergeStatusForRun(runId);
  const merged = mergeState.status === "merged";
  if (mergeState.told) return;
  const ownerRun = (bin: string, args: string[], opts: { timeout: number; input?: string }) =>
    runCommand(bin, args, { ...opts, cwd: p.projectPath });
  const notify = readThreadId(p.notifyThreadId);
  const noticeStart = Date.now();
  const nextLine = merged ? "Merged, but the last steps did not all run. Check the Plane item. Tell the Coordinator what is left open, and Main of each serious finding that was declined or not marked. Replay: change replay " + p.change_id : mergeState.status === "unknown"
    ? "Next: merge status unknown (" + mergeState.detail + ") — check GitHub before retrying land. Replay: change replay " + p.change_id
    : "Next: inspect refusal/error and retry land. Replay: change replay " + p.change_id;
  const summary = [
    "Repo: " + p.repo + " PRs: " + p.prs.join(", "),
    ...(merged ? [] : [detail || (mergeState.status === "unknown" ? "merge status unknown (" + mergeState.detail + ")" : "run did not complete before merge")]),
    nextLine,
  ].join(" | ");
  const res = await endNoticeOnce(ownerRun, "land", runId, {
    run: p.change_id,
    threadId: notify.threadId,
    threadSource: notify.source,
  }, { outcome, summary });
  const noticeRow = {
    ts: new Date().toISOString(),
    change_id: p.change_id,
    action: "end-notice",
    stage: "notify",
    outcome: res.ok ? "sent" : (notify.threadId ? "failed" : "skipped"),
    duration_ms: Math.max(0, Date.now() - noticeStart),
    run: runId || "unknown",
    repo: p.repo,
    prs: p.prs,
    run_outcome: outcome,
    merged: mergeState.status === "unknown" ? "unknown" : merged,
    ...(mergeState.detail ? { merge_lookup_error: mergeState.detail } : {}),
    summary,
    thread_id: notify.threadId,
    thread_source: notify.source,
    ...(res.route ? { route: res.route } : {}),
    ...(res.detail ? { detail: res.detail } : {}),
  };
  try {
    appendAction(noticeRow);
  } catch (err) {
    // When actions.jsonl itself is unusable (e.g. EISDIR), preserve the
    // end-notice and lookup fault in agent-ops/workflows.jsonl without failing onEnd.
    const code = (err as NodeJS.ErrnoException)?.code || "unknown";
    safeWorkflowRow({ workflow: "land", ...noticeRow, action_log_error: code });
  }
}

workflow("land", {
  version: 5,
  payload: Schema.Struct({
    repo: Schema.String, project: Schema.String, projectPath: Schema.String,
    prs: Schema.Array(Schema.Number), heads: Schema.Array(Schema.String), override: Schema.String, change_id: Schema.String,
    notifyThreadId: Schema.optionalKey(Schema.String),
  }),
  returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
  // T3 runs onEnd only when a run actually terminates (cancelled/failed), never
  // when agent.try suspends its fiber. Effect.ensuring fires on every suspend
  // and previously burned the end-notice reservation with a bogus cancel.
  onEnd: Effect.fn(function* (p: Payload, end: { id?: string; outcome?: string; reason?: string }) {
    if (end.outcome === "cancelled" || end.outcome === "failed") {
      yield* Effect.promise(() => notifyNonMerge(p, end.id, end.outcome!, end.reason || ""));
    }
  }),
}, Effect.fn(function* (p: Payload, run: { id: string }) {
  const io = clients(p);
  const log = (stage: string, outcome: string, start: number, extra = {}) => appendAction({
    ts: new Date().toISOString(), change_id: p.change_id, action: "land", stage, outcome,
    duration_ms: Math.max(0, Date.now() - start), run: run.id, repo: p.repo, prs: p.prs, ...extra,
  });
  const attempt = steps(T3, { Effect, Schema }, log);
  const check = async <R>(name: string, stage: string, task: () => Promise<R>): Promise<R> => {
    const start = Date.now();
    const { value, reason } = await logged(log, name, stage, task);
    if (reason === undefined) return value!;
    log("result", "refused", start, { failed_stage: stage, reason });
    throw Error(reason);
  };
  const rows = () => actionLines().flatMap(line => { try { return [JSON.parse(line)]; } catch { return []; } }).filter(row => row.run === run.id);
  const cleanup = (head?: string) => logged(log, "cleanup", "cleanup", () => io.cleanup(run.id, head));
  const approvedOverride = async () => p.override ? overrideTarget(await io.evidence("card", p.override), p.override) : null;
  // land takes every PR in `load` and has it until T3 says this run ended. No other run can add an answer or a mark meanwhile.
  const hold = async (sending: object) => {
    await io.mustHave(p.prs, run.id);
    // Last, so after this row only the merge itself can fail.
    log("merge", "sending", Date.now(), sending);
  };
  // T3 runs a step that was cut off again from its start. Then this only asks GitHub what became of the merge.
  const interrupted = () => check("merge", "merge", async () => {
    try {
      const sent = rows().find(row => row.outcome === "sending");
      if (!sent) throw Error("No merge is on record");
      const merged = await io.confirm(sent, sent);
      if (!sent.pins) throw Error("It merged as " + merged + ", but the log does not say what was in it");
      return { merged, pins: sent.pins, override: sent.override, start: Date.parse(sent.ts) };
    } catch (error) { throw Error("Interrupted. " + (error as Error).message + ". Check GitHub, then run land again"); }
    finally { await cleanup(); }
  });
  const land = async () => {
    const start = Date.now();
    if (rows().some(row => row.action === "land")) return interrupted();
    log("load", "started", start);
    const { pins, override, personal, base, intents } = await check("load", "load", async () => {
      const { pins, base } = await io.pinAll(p.prs);
      const moved = pins.find((item, i) => item.head !== p.heads[i]);
      if (moved) throw Error("#" + moved.pr + " has another head than when land was started. Run land again");
      const override = await approvedOverride();
      if (override && (pins.length !== 1 || override.repo !== p.repo || override.pr !== pins[0].pr || override.head !== pins[0].head)) {
        throw Error("Override must name the exact repository, PR and head");
      }
      if (override) log("load", "authorized", Date.now(), { action: "override-check", ...override });
      // In order, so of two batches with the same PRs one gets them all.
      for (const pr of p.prs.toSorted((a, b) => a - b)) await io.take(pr, run.id);
      const admitted = await io.admit(pins, base, override);
      return { pins, override, personal: admitted.every(item => item.bar === "personal"), base, intents: admitted.map(item => item.intent) };
    });
    // The last place that writes the issue of a request. Nothing merges without one, except work that needs no yes and requests from before the public text.
    for (const intent of new Map(intents.filter(writesIssue).map(item => [item.sha256, item])).values()) {
      await check("issue", "issue", async () => {
        const { url, noted } = await ensureIssue(intent, p.projectPath);
        log("issue", "ready", start, { intent: intent.sha256, issue: url, plane_noted: noted });
      });
    }
    const required = await check("protection", "compose", () => io.protection(personal));
    const combined = await check("compose", "compose", () => io.compose(pins, required, override ? base : undefined));
    try {
      const target = await check("integration", "compose", async () => {
        if (override) {
          if (combined.head !== override.head) throw Error("Override cannot authorize an integration head");
          return pins[0];
        }
        return io.integrate(combined, pins, run.id);
      });
      await check("full-ci", "compose", async () => {
        await io.ci(target, required, pins);
        log("compose", "tested", start, { ...combined, pr: target.pr });
      });
      if (!override) await check("publish-status", "merge", async () => {
        await io.mustHave(p.prs, run.id);
        await io.api("statuses/" + target.head, "-f", "context=land/reviewed", "-f", "state=success");
      });
      await check("premerge", "merge", () => io.premerge(target, combined, pins, override, personal, required));
      const merged = await check("merge", "merge", () => io.merge(target, combined, pins, override, hold));
      return { merged, pins: pins.map(item => noteOf(p.repo, item)), override, start };
    } finally {
      if (pins.length > 1 || combined.head !== pins[0].head) await cleanup(combined.head);
    }
  };
  const body = Effect.gen(function* () {
    const landed = yield* attempt("land", "land", land);
    if (landed.reason) return { outcome: "refused", summary: landed.reason };
    const { merged, pins, override, start }: Awaited<ReturnType<typeof land>> = landed.value;
    // The merge stands whatever happens here. Each step logs its own row.
    const link = (item: { pr: number }) => "https://github.com/" + p.repo + "/pull/" + item.pr;
    const ownerRun = (bin: string, args: string[], opts: { timeout: number; input?: string }) => runCommand(bin, args, { ...opts, cwd: p.projectPath });
    // The log knows of a step that ended just before T3 stopped and could not save it.
    const once = (name: string, task: () => Promise<unknown>) => attempt(name, "after-merge", async () => {
      if (!rows().some(row => row.step === name && row.outcome === "ok")) await task();
    });
    // One row for each serious finding the lead declined, for the digest.
    yield* once("serious-declined", async () => {
      for (const { pr, head } of pins) {
        const record = readRecord(p.repo, pr, run.id);
        for (const { id, reviewer, serious, breaks, reason } of record ? withMark(record, "declined") : []) {
          if (serious) log("after-merge", "declined", Date.now(), { action: "serious-declined", pr, head, reviewer, finding: id, text: breaks, reason });
        }
      }
    });
    // What each repair says of the fault it repairs. The Monday page counts the rows here, and the words go to the review log.
    yield* once("caused-by", async () => {
      const repairs = pins.flatMap(({ pr, caused }) => caused ? { pr, ...caused } : []);
      for (const { text, ...said } of repairs) {
        if (!rows().some(row => row.action === "caused-by" && row.pr === said.pr)) log("after-merge", said.outcome, Date.now(), { action: "caused-by", ...said });
      }
      for (const { pr, cause, text } of repairs) if (cause) logEscape(p.repo + "#" + pr, cause, text!);
    });
    for (const key of new Set<string>(pins.map(item => item.plane))) {
      yield* once("plane-" + key, async () => {
        const cited = pins.filter(item => item.plane === key);
        const left = cited.flatMap(item => item.left || []);
        const plane = makePlaneClient(ownerRun, planeItemBin(undefined));
        const noted = await plane.comment(key, "Merged " + cited.map(link).join(", ") + " as " + merged + "." +
          (left.length ? " Remaining: " + left.join("; ") : ""));
        const moved = await (left.length ? plane.transition(key, "In Progress", "started") : plane.transition(key, "Done", "completed"));
        if (!noted || !moved.ok) throw Error("Plane " + key + ": comment " + (noted ? "added" : "failed") + ", state " + (moved.ok ? "moved" : moved.detail));
      });
    }
    // The issue the tool wrote. GitHub itself closes one that a PR links with `Closes`.
    for (const key of new Set<string>(pins.flatMap(item => item.intent || []))) {
      yield* once("issue-" + key, async () => {
        const issue = savedIssue(key);
        if (!issue) return;
        const cited = pins.filter(item => item.intent === key);
        const left = cited.flatMap(item => item.left || []);
        const older = new Set(cited.flatMap(item => item.older || []));
        older.delete("#" + issue.number);
        await io.gh("issue", "comment", String(issue.number), "--body", "Merged " + cited.map(item => "#" + item.pr).join(", ") + " as " + merged + "." +
          (older.size ? " An older issue on the same subject: " + [...older].join(", ") + "." : "") +
          (left.length ? " Remaining: " + left.join("; ") : ""));
        if (!left.length) await io.gh("issue", "close", String(issue.number), "--reason", "completed");
      });
    }
    const tell = (name: string, thread: () => Promise<string>, toOwner: boolean) => once(name, async () => {
      if (mergeStatusForRun(run.id).told) return;
      // An override needs no review, but the message still says what a review found.
      const records = pins.flatMap(item => readRecord(p.repo, item.pr, run.id) ?? []);
      const left = leftOpen(records, toOwner);
      if (toOwner && !left.length) return;
      const sent = await sendToThread(ownerRun, await thread(), [
        "Merged " + pins.map(item => item.title + " " + link(item)).join(", ") + (override ? (records.some(record => record.rounds.length) ? "" : " without a review") + ", by the owner's override." : "."),
        ...left,
      ].join("\n"));
      if (!sent.ok) throw Error("The message was not sent: " + sent.detail);
    });
    // Without the payload's thread: that can be the lead's own.
    yield* tell("tell-coordinator", async () => readThreadId().threadId, false);
    yield* tell("tell-main-serious", () => io.evidence("main"), true);
    yield* step("receipt", { returns: Schema.String }, Effect.gen(function* () {
      return yield* Effect.promise(async () => {
        log("result", override ? "approved" : "merged", start,
          { ...receipt(merged, override || undefined), attempts: attemptsFrom(actionLines(), p.repo, p.prs, run.id) });
        return merged;
      });
    }));
    return { outcome: "merged", summary: merged };
  });
  const result = yield* body;
  if (result.outcome !== "merged") yield* Effect.promise(() => notifyNonMerge(p, run.id, result.outcome, result.summary));
  return result;
}));
