// What `land` asks of a PR before it merges, and the look that finds every PR that is ready.
// Nothing here merges, and no question for the owner opens unless the caller gives a way to open one.
import { spawnSync } from "node:child_process";
import { homedir } from "node:os";
import { appendAction } from "../change/actionlog.ts";
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { answered, legacyReservedDecision, reservedQuestion } from "../change/intent.ts";
import type { overrideTarget } from "../change/override.ts";
import { fitsKey, fitsQuestion, markKey, markQuestion, openReasons, refusedBefore, shownDoubts } from "../change/review.ts";
import { loadSeatModels } from "../seats/load-seat-models.ts";
import { landIo, readRecord, requiredReviewers, sha } from "./land-io.ts";
import type { Loaded, Pin } from "./land-io.ts";

export type Protection = { names: string[]; strict: boolean } | null;
export type Combined = { base: string; head: string; tree: string };
export type Question = { key: string; decision: string };
export type Override = ReturnType<typeof overrideTarget> | null;
/** A PR that `land` leaves out, and why. */
export type Left = { pr: number; reason: string };
const unanswered = (reason: string) => /Await owner decision\b/.test(reason);
/** A refusal here is about this one PR: the others can go on without it. */
export function about<T>(pr: number, task: Promise<T>): Promise<T> {
  return task.catch(error => { throw Object.assign(error, { pr }); });
}

export function landReady(p: { repo: string; projectPath: string }, openCard?: (request: Question) => Promise<string>) {
  const io = landIo(p);
  const { home, run, git, api, evidence, current } = io;
  // The card with this question. Without a way to open one, only a card that has its answer counts.
  const asked = async (pr: number, request: Question): Promise<string> => {
    const id = openCard ? await openCard(request) : (await evidence("answer", request.key))?.id;
    if (!id) throw Error("Await owner decision: only `land " + pr + "` asks for it");
    return id;
  };
  // With `read`, the card may be worded another way, as long as the owner read each of these texts on it.
  const approved = async (id: string, request: Question, read?: string[], altDecision?: string) => {
    const card = await evidence("card", id).catch(() => { throw Error("Await owner decision " + id + ", then retry land"); });
    answered(card, id, request.key, "approve");
    const matches = read
      ? read.every(text => card.decision.includes(text))
      : card.decision === request.decision || (altDecision !== undefined && card.decision === altDecision);
    if (!matches) throw Error("Owner decision " + id + " does not match this request");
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
    const reasons = override ? [] : openReasons(record, item.head, item.intent.sha256, await requiredReviewers(record, loadSeatModels().reviewers, evidence));
    if (!record) return reasons;
    for (const [id, mark] of Object.entries(record.marks)) if ((mark.card || override) && mark.mark !== "fixed") {
      const prefix = markKey(record, id);
      try {
        if (override) await laterNo(prefix, override);
        else {
          const request = markQuestion(record, id, mark);
          const previous = await evidence("duplicate", mark.card, prefix, request.key);
          await approved(previous?.id ?? mark.card, { key: previous?.key ?? request.key, decision: request.decision });
        }
      } catch (error) {
        reasons.push(id + ": " + (error as Error).message);
      }
    }
    // The owner's no is about the fault, whatever ID a later round gives it. So the fault has to be fixed.
    for (const { id, before, answeredAt } of await refusedBefore(record, key => evidence("answer", key))) {
      if (record.marks[id]?.mark === "fixed" || (override && Date.parse(answeredAt) < Date.parse(override.answeredAt!))) continue;
      reasons.push(id + " is " + before + " again, and the owner said no to this fault. Fix it");
    }
    // The lead settles the doubt of one reviewer, and every doubt on personal work.
    const request = item.bar === "shared" && fitsQuestion(record);
    if (request && reasons.every(unanswered)) {
      await (override ? laterNo(fitsKey(record), override) : asked(item.pr, request).then(id => approved(id, request, shownDoubts(record).map(item => item.breaks.replace(/\s+/g, " "))))).catch(error => reasons.push("reviewers said it does not fit what the owner approved. " + error.message));
    }
    return reasons;
  };
  // Owner comments, approval and review. Checked before the tests and again just before the merge.
  const admit = (item: Pin, base: string, override: Override = null): Promise<Loaded> => about(item.pr, (async () => {
    const { pr, head } = item;
    await comments(pr);
    const loaded = await io.load(item, base);
    // A card without an answer does not stop the try, so that it opens every card. A "no" does.
    const waiting: string[] = [];
    const request = reservedQuestion(loaded.intent, pr, head);
    if (request) await asked(pr, request).then(id => approved(id, request, undefined, legacyReservedDecision(loaded.intent, pr, head))).catch(error => {
      if (!unanswered(error.message)) throw error;
      waiting.push("#" + pr + ": " + error.message + ".");
    });
    const open = await reviewOpen(loaded, override);
    if (open.length) waiting.push((override ? "The override does not answer this. " : "The review is not complete. ") + "#" + pr + ": " + open.join("; ") + ". See change settle <pr>, or run change review <pr>.");
    if (waiting.length) throw Error(waiting.join(" "));
    return loaded;
  })());
  // Re-check local review/decision records for a later "no" immediately before `gh pr merge` (no GitHub calls).
  const checkLaterNo = (pr: number, bar: Loaded["bar"], override: NonNullable<Override>): Promise<void> => about(pr, (async () => {
    const open = await reviewOpen({ pr, bar } as Loaded, override);
    if (open.length) throw Error("The override does not answer this. #" + pr + ": " + open.join("; ") + ". See change settle <pr>, or run change review <pr>.");
  })());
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
  const signals = async (head: string, runs: any[], release = false) => {
    // Publication also checks every other signal. Only the same workflow's
    // successful aggregate can account for a cancelled hosted Mac.
    const aggregate = release && p.repo === "cartwmic/dotfiles" && runs.find(c =>
      c.name === "ci-ok" && c.app?.slug === "github-actions" && c.status === "completed" && c.conclusion === "success");
    const results: { name: string; state: string; optional?: boolean }[] = [];
    for (const check of runs) {
      if (check.name === "land/reviewed") continue;
      if (check.head_sha !== head) throw Error("Unexpected check head");
      const state = check.status === "completed" ? check.conclusion : "pending";
      if (state === "cancelled" && check.name === "mise-tests" && check.app?.slug === "github-actions" &&
          aggregate && aggregate.check_suite?.id && check.check_suite?.id === aggregate.check_suite.id) continue;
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
  // With no time to wait, tests that have not ended are a refusal. A `red` refusal says that they failed.
  const ci = async (target: Pin, required: Protection, pins: Pin[], wait = Number(process.env.MERGE_GATE_WAIT_MS) || 30 * 60_000, release = false) => {
    const deadline = Date.now() + wait;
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
      // A job that GitHub cancelled says nothing about the change, and ci-ok fails for it too. Another job that failed does say something.
      const ended = (how: string) => runs.some((run: any) => run.name !== "ci-ok" && run.conclusion === how);
      const failed = (why: string) => Object.assign(Error(why), { red: ended("failure") || !ended("cancelled") });
      const pending: string[] = [];
      if (!required) {
        const missing = new Set(expected);
        const results = await signals(target.head, runs, release);
        for (const { name, state, optional } of results) {
          missing.delete(name);
          if (optional && !expected.has(name)) continue;
          if (state === "pending") pending.push(name);
          else if (state !== "success") throw failed("Failed " + name);
        }
        pending.push(...missing);
        if (integration && !results.length && !expected.size) pending.push("integration CI");
        if (!integration && !results.length) {
          activeWorkflows ??= await hasActiveWorkflows();
          if (activeWorkflows) pending.push("GitHub Actions checks");
        }
      }
      for (const name of required?.names ?? []) {
        // Closing and reopening a PR tests the same head again. For plain `land` the newest result counts, as on GitHub.
        // `land <pr>` and an override, which can open a card, still refuse two results.
        const [check, older] = runs.filter((c: any) => c.name === name && c.app?.slug === "github-actions").sort((a: any, b: any) => b.id - a.id);
        if ((older && openCard) || (check && check.head_sha !== target.head)) {
          throw Error("Ambiguous GitHub Actions " + name + " on " + target.head);
        }
        if (!check || check.status !== "completed") pending.push(name);
        else if (check.conclusion !== "success") throw failed("Require successful GitHub Actions " + name + " on " + target.head);
      }
      if (!pending.length) {
        if (required && p.repo === "cartwmic/dotfiles") {
          const items = new Map([...pins, target].map(pin => [pin.pr, pin]));
          await Promise.all([...items.values()].map(async item => {
            const pull = await api("pulls/" + item.pr);
            if (pull.head.sha !== item.head) throw Error("Pull request changed. Restart land");
            if (!pull.merge_commit_sha) return;
            const merge = sha(pull.merge_commit_sha);
            const pages = await api("commits/" + merge + "/statuses?per_page=100", "--paginate", "--slurp");
            if (pages.flat().some((row: any) => row.context.toLowerCase().startsWith("mini/mise-tests/") &&
                row.state === "failure" && row.creator.id === pull.base.repo.owner.id))
              throw failed("Mini failed on " + merge + ". Investigate before landing");
          }));
        }
        return;
      }
      if (Date.now() >= deadline) throw Error((wait ? "Timed out waiting for " : "Not finished yet: ") + pending.join(", ") + " on " + target.head);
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
      if (fork === item.head) throw Object.assign(Error("PR already included in the combined tree"), { pr: item.pr });
      if (fork === head) head = item.head;
      else {
        const tree = sha(await about(item.pr, git("merge-tree", "--write-tree", head, item.head).catch(error => {
          throw Error("It clashes with main" + (head === base ? "" : " or with a change taken before it") + ". " + error.message);
        })));
        head = sha(await git("commit-tree", tree, "-p", head, "-p", item.head, "-m", "Compose #" + item.pr));
      }
    }
    const tree = sha(await git("rev-parse", head + "^{tree}"));
    // Main alone. GitHub opens no PR without a commit, so it gets an empty one.
    if (!pins.length) head = sha(await git("commit-tree", tree, "-p", base, "-m", "Test main alone"));
    if (required?.strict === false && pins.length === 1 && head === pins[0].head) {
      if (overrideBase) throw Error("Non-strict protection requires integration. An override cannot authorize a new head.");
      head = sha(await git("commit-tree", tree, "-p", base, "-p", head, "-m", "Compose #" + pins[0].pr));
    }
    return { base, head, tree };
  };
  // Every open PR, in the order of their numbers: the ones that can merge together now, and why each other one cannot.
  const look = async (): Promise<{ pins: Pin[]; left: Left[] }> => {
    const left: Left[] = [];
    const leave = (pr: number, error: Error) => {
      left.push({ pr, reason: error instanceof SyntaxError ? "Invalid JSON" : error.message });
      left.sort((a, b) => a.pr - b.pr);
    };
    let pins: Pin[] = [];
    const open = (await api("pulls?state=open&per_page=100", "--paginate", "--slurp")).flat();
    for (const info of open.toSorted((a: any, b: any) => a.number - b.number)) {
      try { pins.push(io.toPin(info)); } catch (error) { leave(info.number, error as Error); }
    }
    const base = await io.fetchAll(pins);
    const ready = await Promise.all(pins.map(async item => {
      try {
        const { bar } = await admit(item, base);
        await ci(item, await protection(bar === "personal"), [item], 0);
        await io.free(item.pr);
        return true;
      } catch (error) { leave(item.pr, error as Error); }
    }));
    pins = pins.filter((_, i) => ready[i]);
    while (pins.length) {
      try { await compose(pins, null); break; } catch (error) {
        const { pr } = error as { pr?: number };
        if (!pr) throw error;
        leave(pr, error as Error);
        pins = pins.filter(item => item.pr !== pr);
      }
    }
    return { pins, left };
  };
  return { ...io, comments, admit, checkLaterNo, protection, ci, compose, look };
}

async function miniTest(pr: number) {
  const repo = "cartwmic/dotfiles";
  const gate = landReady({ repo, projectPath: process.cwd() });
  const { api, git } = gate;
  const started = Date.now();
  const details: Record<string, unknown> = { pr };
  const log = (outcome: string) => appendAction({
    action: "mini-test", outcome, change_id: repo + "#" + pr, ts: new Date().toISOString(),
    duration_ms: Date.now() - started, ...details,
  });
  const admit = async () => {
    const repository = JSON.parse(await gate.run("gh", ["api", "repos/" + repo]));
    const owner = repository.owner?.id;
    if (repository.full_name !== repo || !Number.isSafeInteger(owner) || owner <= 0)
      throw Error("Cannot verify the repository owner");
    const account = JSON.parse(await gate.run("gh", ["api", "user"]));
    if (account.id !== owner) throw Error("Sign in as the repository owner");
    const info = await api("pulls/" + pr);
    const pin = gate.toPin(info);
    if (pin.pr !== pr || !pin.branch || info.user.id !== owner || info.head.repo.owner.id !== owner ||
        info.base.repo.full_name !== repo || info.base.repo.owner.id !== owner) throw Error("Expected the owner's branch");
    const base = await gate.fetchAll([pin]);
    await gate.admit(pin, base);
    const merge = sha(info.merge_commit_sha);
    await git("fetch", "--no-tags", "origin", "refs/pull/" + pr + "/merge");
    if (info.base.sha !== base || await git("--no-replace-objects", "show", "-s", "--format=%P", merge) !== base + " " + pin.head ||
        await git("rev-parse", "FETCH_HEAD") !== merge) throw Error("Expected the current merge of main and the reviewed head");
    return { merge, base, head: pin.head, branch: pin.branch, owner };
  };
  const unassigned = (job: any) => job.runner_id === 0 && job.runner_name === "" &&
    job.runner_group_id === 0 && job.runner_group_name === "" && Array.isArray(job.steps) && !job.steps.length;
  const workerEnv = { HOME: gate.home, PATH: process.env.PATH };
  if (spawnSync("mini-worker", ["check-origin"], { env: workerEnv, stdio: ["ignore", "inherit", "inherit"] }).status !== 0)
    throw Error("Check mini-worker and the trusted dotfiles checkout before starting");
  const reviewed = await admit();
  const { merge, head, branch, base, owner } = reviewed;
  const latest = async () => {
    const page = await api("actions/workflows/ci.yml/runs?event=pull_request&head_sha=" + head + "&per_page=100");
    const runs = page.workflow_runs;
    if (!runs.length || page.total_count !== runs.length) throw Error("Cannot identify the latest CI run");
    const newest = Math.max(...runs.map((r: any) => r.run_number));
    const [run, duplicate] = runs.filter((r: any) => r.run_number === newest);
    const [link, other] = run.pull_requests;
    if (duplicate || other || link?.number !== pr || link.head.sha !== head || link.base.sha !== base ||
        run.event !== "pull_request" || run.path !== ".github/workflows/ci.yml" || run.head_sha !== head ||
        run.head_branch !== branch || run.head_repository.full_name !== repo || run.head_repository.owner.id !== owner ||
        run.actor.id !== owner || run.triggering_actor.id !== owner) throw Error("CI does not match the reviewed pull request");
    const jobs = await api("actions/runs/" + run.id + "/attempts/" + run.run_attempt + "/jobs?per_page=100");
    const [job, extra] = jobs.jobs.filter((j: any) => j.name === "mise-tests");
    if (jobs.total_count !== jobs.jobs.length || !job || extra || job.run_id !== run.id || job.run_attempt !== run.run_attempt ||
        job.head_sha !== head || job.labels.length !== 1 || job.labels[0] !== "macos-15-intel" ||
        ![run.id, run.run_attempt, job.id].every(n => Number.isSafeInteger(n) && n > 0)) throw Error("Ambiguous Mac job");
    const [gate, duplicateGate] = jobs.jobs.filter((j: any) => j.name === "ci-ok");
    const open = ["queued", "in_progress"].includes(run.status) && !duplicateGate &&
      (!gate || (gate.run_id === run.id && gate.run_attempt === run.run_attempt && gate.head_sha === head &&
        gate.conclusion === null && ["queued", "waiting", "pending", "in_progress"].includes(gate.status)));
    return { job, open };
  };
  const closed = "Cannot confirm ci-ok is still open. Start a new GitHub CI attempt";
  const { job: first, open } = await latest();
  if (!open) throw Error(closed);
  const context = "mini/mise-tests/" + first.run_id + "/" + first.run_attempt;
  const description = "reviewed " + merge + " job " + first.id;
  Object.assign(details, { context, merge, job: first.id });
  const stalled = async (job: any) => job.status === "completed" && job.conclusion === "cancelled" && unassigned(job) &&
    Date.parse(job.completed_at) - Date.parse(job.created_at) >= 900_000 &&
    (await api("check-runs/" + job.id + "/annotations")).some((n: any) =>
      n.message === "The job was not acquired by Runner of type hosted even after multiple attempts");
  const verdicts = async () => {
    const statuses = await api("commits/" + merge + "/statuses?per_page=100", "--paginate", "--slurp");
    return statuses.flat().filter((s: any) => s.context.toLowerCase() === context);
  };
  const post = async (state: string) => {
    const sent = await api("statuses/" + merge, "-f", "context=" + context, "-f", "description=" + description, "-f", "state=" + state);
    if (sent.creator.id !== owner || sent.context !== context || sent.description !== description || sent.state !== state)
      throw Error("Cannot confirm the Mini verdict on GitHub");
    return sent.id;
  };
  const queued = first.status === "queued" && first.conclusion === null && unassigned(first) &&
    Date.now() - Date.parse(first.created_at) >= 900_000;
  if (!queued && !await stalled(first)) throw Error("Only start after 15 minutes queued without a Mac");
  if ((await verdicts()).length) throw Error("Mini verdict already submitted");
  const pending = await post("pending");
  log("started");
  const worker = spawnSync("mini-worker", ["test", merge, base], {
    env: { ...workerEnv, MINI_CONTEXT: context, MINI_PENDING_ID: String(pending) }, stdio: ["ignore", "inherit", "inherit"],
  });
  if (worker.status !== 0 && worker.status !== 1) {
    await post("error");
    throw Error("Mini unavailable. Use the hosted Mac result");
  }
  const state = worker.status === 0 ? "success" : "failure";
  details.mini = state;
  const currentJob = async () => {
    const { job, open } = await latest();
    if (job.id !== first.id || job.run_id !== first.run_id || job.run_attempt !== first.run_attempt)
      throw Error("Mac job changed. Check the new attempt");
    if (["success", "failure"].includes(job.conclusion) && job.conclusion !== state) {
      details.hosted = job.conclusion;
      log("disagreement");
      throw Error("DISAGREEMENT: Mini " + state + ", GitHub Mac " + job.conclusion + ". Stop landing and investigate " + merge);
    }
    return { job, open };
  };
  try {
    const again = await admit();
    if (again.owner !== owner || again.merge !== merge || again.base !== base || again.head !== head || again.branch !== branch)
      throw Error("Reviewed change moved. Start a new GitHub CI attempt");
    const rows = await verdicts();
    if (rows.length !== 1 || rows[0].id !== pending || rows[0].state !== "pending" || rows[0].creator.id !== owner)
      throw Error("Mini verdict changed");
    const { open } = await currentJob();
    if (!open && state === "success") throw Error(closed);
  } catch (error) {
    await post(state === "success" ? "error" : "failure");
    throw error;
  }
  await post(state);
  log("submitted");
  console.log("Mini " + state + ". Following https://github.com/" + repo + "/actions/runs/" + first.run_id + "/job/" + first.id);
  for (;;) {
    const { job } = await currentJob();
    if (job.status === "completed") {
      details.hosted = job.conclusion;
      const cancelled = await stalled(job);
      log("finished");
      if (state !== "success" || !(job.conclusion === "success" || cancelled))
        throw Error("Mini " + state + ", GitHub Mac " + job.conclusion + ". Check ci-ok before landing");
      console.log("GitHub Mac " + job.conclusion + ". Check ci-ok for the required verdict.");
      return;
    }
    if (!["queued", "in_progress", "waiting", "pending"].includes(job.status)) throw Error("Unknown hosted Mac job state");
    await timers.setTimeout(15_000);
  }
}

if (process.argv[1] === path.join(homedir(), ".local/share/agent-harness/workflow_clients/land-ready.ts")) {
  const [, , command, number] = process.argv;
  if (command !== "mini-test" || process.argv.length !== 4 || !/^[1-9]\d*$/.test(number) || !Number.isSafeInteger(Number(number)))
    throw Error("Use land-ready.ts mini-test PR_NUMBER");
  const started = Date.now();
  miniTest(Number(number)).catch(error => {
    if (!error.message.startsWith("DISAGREEMENT:")) appendAction({
      action: "mini-test", outcome: "refused", change_id: "cartwmic/dotfiles#" + number,
      ts: new Date().toISOString(), duration_ms: Date.now() - started,
      reason: error instanceof SyntaxError ? "Invalid JSON" : error.message,
    });
    console.error(error.message);
    process.exitCode = 1;
  });
}
