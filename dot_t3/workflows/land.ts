// Manual T3 workflow. Everything up to the merge is one step that does its work only once. The steps after it are journaled.
// It checks that the review is complete for the exact head. It never judges what the reviewers said.
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { appendAction } from "../../.local/share/agent-harness/change/actionlog.ts";
import { overrideTarget, receipt } from "../../.local/share/agent-harness/change/override.ts";
import { leftOpen, withMark } from "../../.local/share/agent-harness/change/review.ts";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { bareId, collectNotices, collectUpdate, noticeSetting, endNoticeOnce, jobAt, readThreadId, safeWorkflowRow, sendToThread } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { actionLines, askedAt, causedBy, field, logEscape, logged, readRecord, sha, steps } from "../../.local/share/agent-harness/workflow_clients/land-io.ts";
import type { Pin } from "../../.local/share/agent-harness/workflow_clients/land-io.ts";
import { about, landReady } from "../../.local/share/agent-harness/workflow_clients/land-ready.ts";
import type { Combined, Left, Override, Protection, Question } from "../../.local/share/agent-harness/workflow_clients/land-ready.ts";
import { makePlaneClient, planeItemBin } from "../../.local/share/agent-harness/workflow_clients/plane-item.ts";

const { workflow, step } = T3;
type Payload = {
  repo: string; project: string; projectPath: string; prs: number[]; heads: string[]; override: string; change_id: string;
  // Plain `land`: these are all the PRs that were ready. It asks the owner nothing, and leaves out a PR that breaks the batch.
  ready?: boolean;
  objectionUrgent?: boolean;
  notifyThreadId?: string;
  silentNotice?: boolean;
};
// What the steps after the merge need of a PR, as it was when the merge was sent.
const noteOf = (repo: string, { pr, head, title, branch, body, repaired }: Pin) => ({ pr, head, title, ...(repaired ? { repaired } : {}), plane: field(body, "Plane"),
  left: /^Remaining: *(\S.*)$/m.exec(body)?.[1].trim() ?? "", caused: causedBy({ title, branch, body }, repo) });

export function clients(p: Payload) {
  const openCard = async (request: Question & { urgent: boolean }): Promise<string> => {
    // The answer goes to the thread that started land. Without one the Coordinator gets it.
    const existing = await io.evidence("decision-key", request.key);
    if (existing) return existing.runId;
    const starter = readThreadId(p.notifyThreadId);
    const { digest, urgent, ...data } = request;
    let readerText: string | undefined;
    if (digest) {
      const prepared = await runCommand("python3",
        ["-IB", path.join(io.harness, "workflow_clients/words_check.py"), "--prepare-card"],
        { input: JSON.stringify(request), timeout: 180000, cwd: p.projectPath });
      if (prepared.code !== 0 || !prepared.stdout.trim()) throw Error("Could not prepare the decision and its full record");
      readerText = prepared.stdout.trim();
      const hint = prepared.stderr.split("\n").find(line => line.startsWith("Reader suggestion: "));
      if (hint) {
        const message = request.key + " — " + hint;
        const fallback = readThreadId().threadId;
        let delivered = false;
        for (const target of new Set([starter.threadId, fallback])) {
          if (!target) continue;
          const sent = await sendToThread(runCommand, target, message);
          safeWorkflowRow({ workflow: "land", action: "reader-hint", key: request.key, thread_id: target, outcome: sent.ok ? "sent" : "failed" });
          if (sent.ok) {
            delivered = true;
            break;
          }
        }
        if (!delivered) console.error("Reader suggestion could not reach the writer or Coordinator for " + request.key);
      }
    }
    const started = JSON.parse(await io.run("t3", ["workflow", "start", "decision", "--key", request.key,
      "--json", "--input", JSON.stringify({ ...data, urgent: digest || urgent ? urgent : undefined, readerText, ...(starter.source === "payload" ? { replyThreadId: starter.threadId } : {}) })]));
    const id = started.runId ?? started.id ?? started.run?.runId;
    if (!id) throw Error("Could not open the owner decision " + request.key);
    return id;
  };
  const io = landReady(p, p.ready ? undefined : openCard);
  const { home, harness, run, git, api, evidence, current, pin, comments, admit, checkLaterNo, protection } = io;
  const gh = (...args: string[]) => run("gh", [...args, "--repo", p.repo]).then(s => s.trim());
  const remoteFor = async () => (await io.forge()).forge === "gitea" ? "origin" : "https://github.com/" + p.repo + ".git";
  const cleanup = async (runId: string, tested?: string) => {
    const remote = await remoteFor();
    const ref = "refs/heads/land/" + runId;
    const head = tested ?? (await git("ls-remote", remote, ref)).split("\t")[0];
    if (!head) return;
    // Delete only the temporary ref we pushed. A moved ref belongs to someone else.
    await git("push", "--force-with-lease=" + ref + ":" + head, remote, ":" + ref);
  };
  const integrate = async (combined: Combined, pins: Pin[], runId: string) => {
    if (pins.length === 1 && pins[0].head === combined.head) return pins[0];
    const remote = await remoteFor();
    const f = await io.forge();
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
    const title = pins.length ? "Land " + pins.map(item => "#" + item.pr).join(", ") : "Test main alone";
    const body = pins.length ? pins.map(item => "Integrates #" + item.pr + " at " + item.head).join("\n") +
      "\n\n" + [...new Set(pins.map(item => "Plane: " + field(item.body, "Plane")))].join("\n") : "Runs the tests on main without any change. It is never merged.";
    let number: number;
    if (f.forge === "gitea") {
      const created = await io.giteaApi("pulls", { method: "POST", body: { base: "main", head: branch, title, body } });
      number = Number(created?.number);
    } else {
      const url = await gh("pr", "create", "--base", "main", "--head", branch, "--title", title, "--body", body);
      number = Number(url.match(/\/pull\/(\d+)$/)?.[1]);
    }
    if (!number) throw Error("Could not identify integration PR");
    const target = await pin(number);
    if (target.head !== combined.head) throw Error("Integration head changed");
    return target;
  };
  const premerge = async (target: Pin, combined: Combined, pins: Pin[], override: Override, personal: boolean, required: Protection) => {
    const f = await io.forge();
    const all = [...pins, ...(pins.some(item => item.pr === target.pr) ? [] : [target])];
    for (const { pr } of all) {
      await about(pr, run(path.join(home, ".local/bin/public-text-check"), ["--repo", f.repoArg, "--pr", String(pr), "--caller", "land"]));
      await about(pr, run("python3", ["-IB", path.join(harness, "hooks/pr_plane_key.py"), "gate", f.repoArg, String(pr)])
        .catch(() => { throw Error("Plane check failed for #" + pr + ". Check the work item and Plane access."); }));
      if (f.forge === "gitea") {
        await about(pr, run(path.join(home, ".local/bin/ci-main-status"), ["--threads", f.repoArg, String(pr)])
          .catch(() => { throw Error("Unresolved review threads remain on #" + pr + "."); }));
      }
    }
    const checkParityBoard = run("python3", ["-IB", path.join(harness, "hooks/parity_table.py"), "--check-board-items", "--git-dir", p.projectPath, "--ref", combined.head])
      .catch(() => { throw Error("Parity board-item check failed" + (pins.length === 1 ? " for #" + pins[0].pr : "") + ". Every gap in parity_table.py must name an open board item."); });
    await (pins.length === 1 ? about(pins[0].pr, checkParityBoard) : checkParityBoard);
    const latest = await protection(personal);
    if (latest?.strict !== required?.strict || JSON.stringify(latest?.names) !== JSON.stringify(required?.names)) {
      throw Error("Main protection changed. Restart land to compose and test again.");
    }
    if (all.length > pins.length) await comments(target.pr);
    for (const item of pins) await admit(item, combined.base, override);
    for (const before of all) await about(before.pr, pin(before.pr).then(after => {
      if (before.head !== after.head || before.body !== after.body || before.title !== after.title) throw Error("PR changed. Restart land " + before.pr);
    }));
    if (!required && all.length > pins.length && f.forge === "github") {
      await io.ci(target, required, pins, 0);
    }
  };
  const merge = async (target: Pin, combined: Combined, pins: Pin[], override: Override, personal: boolean, hold: (sending: object, beforeSend?: () => Promise<void>) => Promise<void>) => {
    if (override && (p.repo !== override.repo || target.pr !== override.pr || target.head !== override.head)) {
      throw Error("Override does not authorize this merge target");
    }
    // The owner may have written, or taken the override back, since `premerge`. Nothing slower comes after this.
    for (const { pr } of new Set([...pins, target])) await about(pr, comments(pr));
    if (override) overrideTarget(await evidence("card", override.card), override.card);
    if (await current() !== combined.base) throw Error("main moved. Restart land to compose and test again.");
    await hold(
      { ...combined, pr: target.pr, pins: pins.map(item => noteOf(p.repo, item)), override },
      override ? async () => { for (const item of pins) await checkLaterNo(item.pr, personal ? "personal" : "shared", override); } : undefined,
    );
    let failed: Error | undefined;
    const f = await io.forge();
    if (f.forge === "gitea") {
      await io.giteaApi("pulls/" + target.pr + "/merge", {
        method: "POST",
        body: { Do: pins.length > 1 || target.pr !== pins[0].pr ? "merge" : "squash", head_commit_id: target.head, force_merge: Boolean(override) },
      }).catch(error => { failed = error; });
    } else {
      await gh("pr", "merge", String(target.pr), "--match-head-commit", target.head,
        pins.length > 1 || target.pr !== pins[0].pr ? "--merge" : "--squash", ...(override ? ["--admin"] : [])).catch(error => { failed = error; });
    }
    // gh or Gitea can fail after merging.
    return confirm(target, combined).catch(error => { throw failed ?? error; });
  };
  const confirm = async (target: { pr: number; head: string }, combined: Combined): Promise<string> => {
    const f = await io.forge();
    // GitHub or Gitea can acknowledge the merge before the PR read model catches up.
    // Repeat only the read. Never retry the merge or accept a different head.
    const deadline = Date.now() + (Number(process.env.MERGE_GATE_READBACK_MS) || 25_000);
    const poll = Number(process.env.MERGE_GATE_MERGE_RETRY_MS ?? 1000);
    for (;;) {
      const merged = await api("pulls/" + target.pr).catch(() => null);
      if (merged && merged.head.sha !== target.head) throw Error("Pinned merge could not be verified");
      if (merged?.merged === true && merged.merge_commit_sha) {
        const mergeSha = sha(merged.merge_commit_sha);
        let parentSha: string | undefined, treeSha: string | undefined;
        if (f.forge === "gitea") {
          const fetched = await git("fetch", "--no-tags", "origin", "refs/heads/main").then(() => true).catch(() => false);
          if (fetched) {
            parentSha = await git("rev-parse", mergeSha + "^1").catch(() => undefined);
            treeSha = await git("rev-parse", mergeSha + "^{tree}").catch(() => undefined);
          }
        } else {
          const commit = await api("commits/" + mergeSha).catch(() => null);
          if (commit && commit.sha === mergeSha) {
            parentSha = commit.parents?.[0]?.sha;
            treeSha = commit.commit?.tree?.sha;
          }
        }
        if (parentSha !== undefined && treeSha !== undefined) {
          if (parentSha === combined.base && treeSha === combined.tree) return mergeSha;
          const key = "land-fix-" + mergeSha;
          const detail = p.repo + "@" + mergeSha + " expected parent " + combined.base +
            " and tree " + combined.tree + ", read back " + parentSha + " and " + treeSha;
          if (p.ready) throw Error("Merge readback mismatch. Fix forward " + detail);
          const decision = "Fix forward " + p.repo + "? The merged commit did not match what was tested.";
          const background = new Date().toISOString().slice(0, 10) + " The merge check for change " + target.pr +
            " found a mismatch after the change went in. The match between the merged code and the tested version is not verified.";
          const project = p.repo.split("/").at(-1)!.replace(/[-_]+/g, " ");
          const change = merged.title?.trim() ? "The change “" + merged.title.trim() + "”" : "The merged change";
          await openCard({ key, decision, background,
            digest: { question: "Repair the unexpected merge in " + project + " now?", context: change + " differs from the tested version. Its behavior is unverified." },
            recommendation: "Inspect the mismatch and repair it now to avoid building on untested changes.",
            choices: [{ value: "fix-forward", description: "Repair the mismatch now" }, { value: "hold", description: "Wait before repairing it" }], urgent: true });
          throw Error("Merge readback mismatch (" + detail + "). Fix-forward card " + key);
        }
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw Error("Pinned merge could not be verified before timeout. It is not known whether it merged");
      if (poll > 0) await timers.setTimeout(Math.min(poll, remaining));
    }
  };
  return { ...io, integrate, cleanup, premerge, merge, confirm };
}

// `told` says every merge message was delivered; `handled` also counts a deliberate silent skip.
export type MergeLookup = { status: "merged" | "unmerged" | "unknown"; detail?: string; told?: boolean; handled?: boolean };

export function mergeStatusFromLines(lines: string[], runId: string): MergeLookup {
  let corrupt = false, merged = false, sent = false;
  const done = new Set<unknown>();
  const settled = new Set<unknown>();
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
    if (row.outcome === "ok") {
      done.add(row.step);
      settled.add(row.step);
    } else if (row.outcome === "skipped" && row.detail === "silentNotice") {
      settled.add(row.step);
    }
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
  const handled = settled.has("tell-main") || settled.has("tell-coordinator") && settled.has("tell-main-serious");
  if (merged) return { status: "merged", told, handled };
  return corrupt || sent ? { status: "unknown", detail: corrupt ? "corrupt-action-log-line" : "the merge was sent" } : { status: "unmerged" };
}

export function shouldSuppressNonMergeNotice(silentNotice: boolean | undefined, mergeStatus: MergeLookup["status"]): boolean {
  return Boolean(silentNotice && mergeStatus === "unmerged");
}

export function shouldSkipMergeReceipt(opts: {
  silentNotice?: boolean;
  toOwner: boolean;
  override: boolean;
  hasLeftOut: boolean;
  hasCloseNote: boolean;
  hasOpen: boolean;
}): boolean {
  return Boolean(opts.silentNotice && !opts.toOwner && !opts.override && !opts.hasLeftOut && !opts.hasCloseNote && !opts.hasOpen);
}

export function tellStepOutcome(opts: { skippedSilent: boolean; delivered: boolean }): { outcome: "skipped"; detail: "silentNotice" } | { outcome: "ok" } {
  return opts.skippedSilent && !opts.delivered ? { outcome: "skipped", detail: "silentNotice" } : { outcome: "ok" };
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
  if (mergeState.handled) return;
  const ownerRun = (bin: string, args: string[], opts: { timeout: number; input?: string }) =>
    runCommand(bin, args, { ...opts, cwd: p.projectPath });
  const notify = readThreadId(p.notifyThreadId);
  const noticeStart = Date.now();
  const nextLine = merged ? "Merged, but the last steps did not all run. Check the Plane item. Tell the Coordinator what is left open and how many doubts are solved, and first each serious finding that was declined or not marked, except a doubt that its reviewer took back or said again later. Replay: change replay " + p.change_id : mergeState.status === "unknown"
    ? "Next: merge status unknown (" + mergeState.detail + ") — check GitHub before retrying land. Replay: change replay " + p.change_id
    : "Next: inspect refusal/error and retry land. Replay: change replay " + p.change_id;
  const summary = [
    "Repo: " + p.repo + " PRs: " + p.prs.join(", "),
    ...(merged ? [] : [detail || (mergeState.status === "unknown" ? "merge status unknown (" + mergeState.detail + ")" : "run did not complete before merge")]),
    nextLine,
  ].join(" | ");
  const suppress = shouldSuppressNonMergeNotice(p.silentNotice, mergeState.status);
  const res = suppress
    ? { ok: false, detail: "silentNotice" }
    : await endNoticeOnce(ownerRun, "land", runId, {
        run: p.change_id,
        threadId: notify.threadId,
        threadSource: notify.source,
        job: jobAt(notify.threadId, askedAt(p.change_id)),
      }, { outcome, summary });
  if (suppress) {
    safeWorkflowRow({
      workflow: "land",
      run: p.change_id,
      stage: "end-notice",
      outcome: "notify-suppressed",
      reason: "silentNotice",
      run_id: runId ?? null,
      thread_id: notify.threadId,
      thread_source: notify.source,
      run_outcome: outcome,
    });
  }
  const noticeRow = {
    ts: new Date().toISOString(),
    change_id: p.change_id,
    action: "end-notice",
    stage: "notify",
    outcome: suppress ? "skipped" : (res.ok ? "sent" : (notify.threadId ? "failed" : "skipped")),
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
    notifyThreadId: Schema.optionalKey(Schema.String), ready: Schema.optionalKey(Schema.Boolean),
    objectionUrgent: Schema.optionalKey(Schema.Boolean), silentNotice: Schema.optionalKey(Schema.Boolean),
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
  // The PRs this run still has in hand. A PR that is left out goes from here.
  let prs = p.prs;
  const log = (stage: string, outcome: string, start: number, extra = {}) => appendAction({
    ts: new Date().toISOString(), change_id: p.change_id, action: "land", stage, outcome,
    duration_ms: Math.max(0, Date.now() - start), run: run.id, repo: p.repo, prs, ...extra,
  });
  const attempt = steps(T3, { Effect, Schema }, log);
  const check = async <R>(name: string, stage: string, task: () => Promise<R>): Promise<R> => {
    const start = Date.now();
    let cause: { pr?: number; red?: boolean } = {};
    const { value, reason } = await logged(log, name, stage, () => task().catch(error => { cause = error; throw error; }));
    if (reason === undefined) return value!;
    throw Object.assign(Error(reason), { pr: cause.pr, red: cause.red, stage, start });
  };
  const leftOut = (): Left[] => rows().filter(row => row.step === "left-out").toSorted((a, b) => a.pr - b.pr);
  const said = (left: Left[]) => "Left out: " + left.map(({ pr, reason }) => "#" + pr + ": " + reason.replace(/\.$/, "")).join(". ") + ".";
  const rows = () => actionLines().flatMap(line => { try { return [JSON.parse(line)]; } catch { return []; } }).filter(row => row.run === run.id);
  const cleanup = (head?: string) => logged(log, "cleanup", "cleanup", () => io.cleanup(run.id, head));
  const approvedOverride = async () => p.override ? overrideTarget(await io.evidence("card", p.override), p.override) : null;
  // land takes every PR in `load` and has it until T3 says this run ended. No other run can add an answer or a mark meanwhile.
  const hold = async (sending: object, beforeSend?: () => Promise<void>) => {
    await io.mustHave(prs, run.id);
    if (beforeSend) await beforeSend();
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
      return { merged, mergedPr: sent.pr, pins: sent.pins, override: sent.override, start: Date.parse(sent.ts) };
    } catch (error) { throw Error("Interrupted. " + (error as Error).message + ". Check GitHub, then run land again"); }
    finally { await cleanup(); }
  });
  let composedOn = "";
  // Put these PRs on main as one commit and wait for its tests. `then` gets that commit while its temporary branch is still there.
  // With a `base`, main must still be there.
  const tested = async <R>(pins: Pin[], required: Protection, override: Override, base: string, then: (target: Pin, combined: Combined) => Promise<R>): Promise<R> => {
    const start = Date.now();
    const combined = await check("compose", "compose", async () => {
      const combined = await io.compose(pins, required, override ? base : undefined);
      if (base && combined.base !== base) throw Error("main moved. Restart land to compose and test again.");
      return combined;
    });
    composedOn = combined.base;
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
      return await then(target, combined);
    } finally {
      if (combined.head !== pins[0]?.head) await cleanup(combined.head);
    }
  };
  // The tests fail with all of these PRs. Halve them until it is known with which one that starts: the PRs before it pass without it.
  // First main alone: when that is red, no PR is to blame. The checks on main's own commit do not tell, because they reuse the result
  // of the PR that was merged. Nor does a PR that is up to date with main: its tests ran earlier.
  // All of it on the main where the tests failed: what another main does blames nobody.
  let green = "";
  const culprit = async (pins: Pin[], required: Protection): Promise<number> => {
    const start = Date.now(), base = composedOn;
    const passes = (count: number) => tested(pins.slice(0, count), required, null, base, async () => true).catch(error => { if (error.red) return false; throw error; });
    if (green !== base && !await passes(0)) {
      throw Object.assign(Error("Main is red: its tests fail without any of these changes too. Nothing was merged and no change is to blame. Repair main first"), { stage: "compose", start });
    }
    green = base;
    let good = 0, bad = pins.length;
    while (bad - good > 1) {
      const middle = (good + bad) >> 1;
      if (await passes(middle)) good = middle; else bad = middle;
    }
    return pins[bad - 1].pr;
  };
  const merged = async (start: number) => {
    const { pins, override, personal, base } = await check("load", "load", async () => {
      const pins = await Promise.all(prs.map(pr => about(pr, io.pin(pr))));
      const base = await io.fetchAll(pins);
      const moved = pins.find(item => item.head !== p.heads[p.prs.indexOf(item.pr)]);
      if (moved) throw Object.assign(Error("#" + moved.pr + " has another head than when land was started. Run land again"), { pr: moved.pr });
      const override = await approvedOverride();
      if (override && (pins.length !== 1 || override.repo !== p.repo || override.pr !== pins[0].pr || override.head !== pins[0].head)) {
        throw Error("Override must name the exact repository, PR and head");
      }
      if (override) log("load", "authorized", Date.now(), { action: "override-check", ...override });
      // In order, so of two batches with the same PRs one gets them all.
      for (const pr of prs.toSorted((a, b) => a - b)) await about(pr, io.take(pr, run.id));
      let personal = true;
      for (const item of pins) {
        const { bar, intent } = await io.admit(item, base, override);
        if (bar !== "personal") personal = false;
        if (intent.small) item.repaired = intent.small.repaired;
      }
      return { pins, override, personal, base };
    });
    const required = await check("protection", "compose", () => io.protection(personal));
    return tested(pins, required, override, override ? base : "", async (target, combined) => {
      if (!override) await check("publish-status", "merge", async () => {
        await io.mustHave(prs, run.id);
        await io.api("statuses/" + target.head, "-f", "context=land/reviewed", "-f", "state=success");
      });
      await check("premerge", "merge", () => io.premerge(target, combined, pins, override, personal, required));
      const merged = await check("merge", "merge", () => io.merge(target, combined, pins, override, personal, hold));
      return { merged, mergedPr: target.pr, pins: pins.map(item => noteOf(p.repo, item)), override, start };
    }).catch(async error => {
      if (!p.ready || !error.red || error.stage !== "compose") throw error;
      throw Object.assign(error, { pr: await culprit(pins, required), message: (pins.length > 1 ? "The tests fail when it is added to the others. " : "") + error.message });
    });
  };
  const land = async () => {
    const start = Date.now();
    try {
      if (rows().some(row => row.action === "land")) return await interrupted();
      log("load", "started", start);
      for (;;) {
        try { return await merged(start); } catch (error) {
          const { message, pr } = error as Error & { pr?: number };
          if (!p.ready || !prs.includes(pr!)) throw error;
          log("compose", "refused", Date.now(), { step: "left-out", pr, reason: message });
          if (prs.length === 1) throw Object.assign(error as Error, { message: "Nothing is left to merge. " + said(leftOut()) });
          prs = prs.filter(item => item !== pr);
        }
      }
    } catch (error) {
      prs = p.prs;
      const { stage, message, start: since = start } = error as Error & { stage: string; start?: number };
      if (stage) log("result", "refused", since, { failed_stage: stage, reason: message });
      throw error;
    }
  };
  const body = Effect.gen(function* () {
    const landed = yield* attempt("land", "land", land);
    if (landed.reason) return { outcome: "refused", summary: landed.reason };
    const { merged, mergedPr, pins, override, start }: Awaited<ReturnType<typeof land>> = landed.value;
    prs = pins.map(item => item.pr);
    const left = leftOut();
    // The merge stands whatever happens here. Each step logs its own row.
    const f = yield* Effect.promise(() => io.forge());
    const link = (item: { pr: number }) => f.prUrl(item.pr);
    const ownerRun = (bin: string, args: string[], opts: { timeout: number; input?: string }) => runCommand(bin, args, { ...opts, cwd: p.projectPath });
    // The log knows of a step that ended just before T3 stopped and could not save it.
    const once = (name: string, task: () => Promise<unknown>) => attempt(name, "after-merge", async () => {
      if (!rows().some(row => row.step === name && row.outcome === "ok")) await task();
    });
    let closeNote = "";
    if (f.forge === "gitea") {
      const sources = pins.filter(item => item.pr !== mergedPr);
      if (sources.length) {
        const closed = yield* once("close-gitea-sources", async () => {
          const failed: string[] = [];
          for (const item of sources) {
            try {
              await io.giteaApi("pulls/" + item.pr, { method: "PATCH", body: { state: "closed" } });
            } catch (err) {
              failed.push("#" + item.pr + " (" + String((err as Error)?.message || err) + ")");
            }
          }
          if (failed.length) throw Error("Could not close merged Gitea source PR(s): " + failed.join(", "));
        });
        if (closed.reason) closeNote = closed.reason;
      }
    }
    // One row for each serious finding the lead declined, for the digest.
    yield* once("serious-declined", async () => {
      for (const { pr, head } of pins) {
        const record = readRecord(p.repo, pr, run.id);
        for (const { id, reviewer, serious, already, breaks, reason } of record ? withMark(record, "declined") : []) {
          if (serious && !already) log("after-merge", "declined", Date.now(), { action: "serious-declined", pr, head, reviewer, finding: id, text: breaks, reason });
        }
      }
    });
    // What each repair says of the fault it repairs. The page "Failures that repeat" counts the rows here, and the words go to the review log.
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
          (left.length ? " Remaining: " + left.join("; ") + "." : " Nothing remains in this change.") + " The item stays open.");
        // A merge is not Done: the owner may not have it yet. `plane-item transition` finishes an item.
        const moved = await plane.transition(key, "In Progress", "started");
        if (!noted || !moved.ok) throw Error("Plane " + key + ": comment " + (noted ? "added" : "failed") + ", state " + (moved.ok ? "moved" : moved.detail));
      });
    }
    const tell = (name: string, thread: () => Promise<string>, toOwner: boolean) => {
      let stepOutcome: { outcome: "ok" | "skipped"; detail?: string } = { outcome: "ok" };
      const tellLog = (stage: string, outcome: string, start: number, extra?: object) =>
        outcome === "ok" && stepOutcome.outcome === "skipped"
          ? log(stage, "skipped", start, { ...extra, ...(stepOutcome.detail ? { detail: stepOutcome.detail } : {}) })
          : log(stage, outcome, start, extra);
      return steps(T3, { Effect, Schema }, tellLog)(name, "after-merge", async () => {
        stepOutcome = { outcome: "ok" };
        const prior = rows().find(row => row.step === name && (row.outcome === "ok" || row.outcome === "skipped"));
        if (prior) {
          if (prior.outcome === "skipped") stepOutcome = { outcome: "skipped", detail: prior.detail };
          return;
        }
        if (mergeStatusForRun(run.id).handled) return;
        // An override needs no review, but the message still says what a review found.
        const records = pins.flatMap(item => readRecord(p.repo, item.pr, run.id) ?? []);
        const catchUp = noticeSetting() === "catch-up";
        if (toOwner && !catchUp && !leftOpen(records, true).length && !pins.some(item => item.repaired)) return;
        const usual = catchUp && toOwner ? "main" : await thread();
        const main = !toOwner ? await io.evidence("main").catch(() => "") : "";
        const groups = new Map<string, ReturnType<typeof noteOf>[]>();
        const add = (target: string, item: ReturnType<typeof noteOf>) => {
          if (!groups.has(target)) groups.set(target, []);
          groups.get(target)!.push(item);
        };
        const warnings = new Set<number>();
        const routeReceipts = !toOwner && !override && !left.length && collectNotices();
        const isOther = (id: string) => {
          const bare = bareId(id);
          return !!bare && bare !== bareId(usual) && bare !== bareId(main);
        };
        const openLead = async (review?: string) => {
          const fromReview = review ? await io.evidence("review-lead", review).catch(() => "") : "";
          return isOther(fromReview) ? fromReview : "";
        };
        for (const item of pins) {
          const record = records.find(r => r.pr === item.pr);
          const review = record?.rounds.at(-1)?.run;
          const unmarked = !toOwner && !override && !left.length && !!record && withMark(record).length > 0;
          const routine = routeReceipts && record && review && !withMark(record).length &&
            !withMark(record, "follow-up").length && !withMark(record, "declined").some(f => f.serious);
          const lead = unmarked || routine ? await openLead(review) : "";
          if (lead) {
            add(lead, item);
            continue;
          }
          if (catchUp && !toOwner && record && record.rounds.at(-1)?.head === item.head &&
              withMark(record).some(f => f.serious && f.round === record.rounds.length)) {
            warnings.add(item.pr);
          }
          add(usual, item);
        }
        const failures: string[] = [];
        let delivered = false;
        let skippedSilent = false;
        for (const [target, items] of groups) {
          const included = records.filter(r => items.some(item => item.pr === r.pr));
          const job = [...new Set(items.map(item => item.plane))].join(", ");
          const repairs = toOwner ? items.filter(item => item.repaired).map(item => "Small repair: " + item.repaired) : [];
          const open = leftOpen(included, toOwner);
          const message = toOwner && !catchUp && !open.length ? repairs.join("\n") : [
            "Merged " + items.map(item => item.title + " " + link(item)).join(", ") + (override ? (records.some(record => record.rounds.length) ? "" : " without a review") + ", by the owner's override." : "."),
            ...(left.length && !toOwner ? [said(left)] : []),
            ...(closeNote && !toOwner ? [closeNote] : []),
            ...repairs,
            ...open,
          ].join("\n");
          const routineCoordinator = target === usual && !override && !left.length && !items.some(item => warnings.has(item.pr));
          if (catchUp && (toOwner || routineCoordinator)) {
            const chat = toOwner ? "main" : "coordinator";
            if (!await collectUpdate(ownerRun, chat, message, undefined, job)) {
              failures.push("Could not save the merge for " + chat);
              if (repairs.length) {
                const { ok, detail } = await sendToThread(ownerRun, await thread(), repairs.join("\n"), job);
                if (!ok) failures.push(detail);
              }
            } else {
              delivered = true;
            }
            continue;
          }
          if (shouldSkipMergeReceipt({ silentNotice: p.silentNotice, toOwner, override: Boolean(override), hasLeftOut: left.length > 0, hasCloseNote: Boolean(closeNote), hasOpen: open.length > 0 })) {
            safeWorkflowRow({ workflow: "land", run: run.id, action: "merge-receipt", outcome: "skipped", reason: "silentNotice", thread_id: target, prs: items.map(item => item.pr) });
            skippedSilent = true;
            continue;
          }
          let sent = target !== usual && !(await io.evidence("open-thread", target).catch(() => ""))
            ? { ok: false, detail: "lead chat closed before send" }
            : await sendToThread(ownerRun, target, message, job);
          if (target !== usual) {
            safeWorkflowRow({ workflow: "land", run: run.id, action: "merge-receipt", outcome: sent.ok ? "lead" : "fallback", thread_id: target, prs: items.map(item => item.pr) });
            if (!sent.ok) sent = await sendToThread(ownerRun, usual, message, job);
          }
          if (!sent.ok) failures.push(sent.detail);
          else delivered = true;
        }
        if (failures.length) throw Error("The message was not sent: " + failures.join(", "));
        stepOutcome = tellStepOutcome({ skippedSilent, delivered });
      });
    };
    // Without the payload's thread: that can be the lead's own.
    yield* tell("tell-coordinator", async () => readThreadId().threadId, false);
    yield* tell("tell-main-serious", () => io.evidence("main"), true);
    yield* step("receipt", { returns: Schema.String }, Effect.gen(function* () {
      return yield* Effect.promise(async () => {
        log("result", override ? "approved" : "merged", start,
          { ...receipt(merged, override || undefined), attempts: attemptsFrom(actionLines(), p.repo, prs, run.id) });
        return merged;
      });
    }));
    return { outcome: "merged", summary: merged + (left.length ? ". " + said(left) : "") + (closeNote ? ". " + closeNote : "") };
  });
  const result = yield* body;
  if (result.outcome !== "merged") yield* Effect.promise(() => notifyNonMerge(p, run.id, result.outcome, result.summary));
  return result;
}));
