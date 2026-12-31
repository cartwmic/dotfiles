// What `land` asks of a PR before it merges, and the look that finds every PR that is ready.
// Nothing here merges, and no question for the owner opens unless the caller gives a way to open one.
import * as path from "node:path";
import { execFile } from "node:child_process";
import * as timers from "node:timers/promises";
import { answered, extractStory, formatStory, legacyReservedDecision, legacyShortReservedDecision, questionUrgency, reservedQuestion, storyProblem } from "../change/intent.ts";
import type { CardStory } from "../change/intent.ts";
import type { overrideTarget } from "../change/override.ts";
import { fitsKey, fitsQuestion, legacyMarkDecision, markKey, markQuestion, openReasons, refusedBefore, shownDoubts } from "../change/review.ts";
import { loadSeatModels } from "../seats/load-seat-models.ts";
import { landIo, readRecord, requiredReviewers, sha } from "./land-io.ts";
import type { Loaded, Pin } from "./land-io.ts";

export type Protection = { names: string[]; strict: boolean } | null;
export type Combined = { base: string; head: string; tree: string };
export type Question = {
  key: string; decision: string; recommendation: string; choices: { value: string; description: string }[];
  background?: string; story?: CardStory; digest?: { question: string; context: string };
};
export type Override = ReturnType<typeof overrideTarget> | null;
/** A PR that `land` leaves out, and why. */
export type Left = { pr: number; reason: string };
const unanswered = (reason: string) => /Await owner decision\b/.test(reason);
/** A refusal here is about this one PR: the others can go on without it. */
export function about<T>(pr: number, task: Promise<T>): Promise<T> {
  return task.catch(error => { throw Object.assign(error, { pr }); });
}

export function landReady(p: { repo: string; projectPath: string; objectionUrgent?: boolean }, openCard?: (request: Question & { urgent: boolean }) => Promise<string>) {
  const io = landIo(p);
  const { home, run, git, api, evidence, current } = io;
  // The card with this question. Without a way to open one, only a card that has its answer counts.
  const asked = async (item: Loaded, request: Question, happenedDetail: string, todayDetail: string, kind: "release" | "objection"): Promise<string> => {
    const { pr } = item;
    if (!openCard) {
      const id = (await evidence("answer", request.key))?.id;
      if (!id) throw Error("Await owner decision: only `land " + pr + "` asks for it");
      return id;
    }
    const baseStory = extractStory(item.intent as unknown as Record<string, unknown>);
    const fallbackWhat = item.intent.small?.repaired || item.intent.background || item.intent.lines?.[0] || item.title;
    const fallbackHisWords = baseStory.his_words
      || (/(?:t3-citation|t3-thread):\/\/\S+/i.test(item.intent.source || "") ? item.intent.source : "")
      || ("Origin not found in the records, looked in approved intent " + item.intent.sha256.slice(0, 8));
    const story: CardStory = {
      what: baseStory.what || fallbackWhat,
      happened: new Date().toISOString().slice(0, 10) + " PR #" + pr + " (" + item.title.replace(/\s+/g, " ") + "): " + happenedDetail,
      his_words: fallbackHisWords,
      today: todayDetail,
    };
    const problem = storyProblem(story as unknown as Record<string, unknown>, false);
    if (problem) {
      const existing = await evidence("answer", request.key);
      if (existing?.id) return existing.id;
      throw Error("Cannot open owner card for #" + pr + ": " + problem + " Add story fields (what, happened, his_words, today) on the intent first.");
    }
    const background = formatStory(story);
    const urgent = questionUrgency(item.intent, kind === "objection" ? p.objectionUrgent : undefined);
    if (kind === "release") return await openCard({ ...request, story, background, urgent });
    const [question, ...detail] = request.decision.split(/(?<=\?)\s+/);
    const context = [...new Set([story.what, item.intent.small?.repaired, item.intent.digest?.context && "About the build: " + item.intent.digest.context, "The release is paused until you settle the objection.", ...detail].filter(Boolean))].join(" ");
    return await openCard({ ...request, story, background, urgent, digest: { question, context } });
  };
  // With `read`, the card may be worded another way, as long as the owner read each of these texts on it.
  const approved = async (id: string, request: Question, read?: string[], altDecisions?: Array<string | undefined>) => {
    const card = await evidence("card", id).catch(() => { throw Error("Await owner decision " + id + ", then retry land"); });
    answered(card, id, request.key, "approve");
    const matches = read
      ? read.every(text => card.decision.includes(text))
      : card.decision === request.decision || Boolean(altDecisions?.some(alt => alt !== undefined && card.decision === alt));
    if (!matches) throw Error("Owner decision " + id + " does not match this request");
  };
  // An override wins over a missing answer and over an earlier "no". Only a "no" after it, or without a time, stops the merge.
  const laterNo = async (key: string, override: NonNullable<Override>) => {
    const card = await evidence("answer", key);
    if (card && card.choice !== "approve" && !(Date.parse(card.answeredAt) < Date.parse(override.answeredAt!))) answered(card, card.id, card.key, "approve");
  };
  const comments = async (pr: number) => {
    const f = await io.forge();
    const target = f.repoArg + "#" + pr;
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
          const { answer, pending, withdrawn } = await evidence("history", prefix);
          const duplicate = !mark.cut && withdrawn[mark.card]?.key === request.key;
          if (pending || !answer || (!duplicate && answer.id !== mark.card && answer.choice === "approve"))
            throw Error("Await owner decision " + mark.card + ", then retry land");
          answered(answer, duplicate ? answer.id : mark.card, duplicate ? answer.key : request.key, "approve");
          if (answer.decision !== request.decision && answer.decision !== legacyMarkDecision(record, id, mark)) {
            throw Error("Owner decision does not match this request");
          }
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
    // The lead settles the doubt of one reviewer, except on a small repair, and every doubt on personal work.
    // The last look before an override merges has no request at hand. Any later "no" of the owner counts then.
    const small = !!override || !!item.intent.small;
    const request = item.bar === "shared" && fitsQuestion(record, small);
    if (request && reasons.every(unanswered)) {
      const doubts = shownDoubts(record).map(d => d.breaks.replace(/\s+/g, " "));
      const happenedDetail = small
        ? "a reviewer objected to landing this as a small repair without asking you."
        : "reviewers questioned whether this change delivers what you approved (" + (doubts.join("; ") || "fit disputed") + ").";
      const todayDetail = "PR #" + item.pr + " is paused waiting for your yes or no on whether it fits.";
      await (override ? laterNo(fitsKey(record), override) : asked(item, request, happenedDetail, todayDetail, "objection").then(id => approved(id, request, doubts))).catch(error => reasons.push("reviewers said it does not fit what the owner approved. " + error.message));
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
    const reservedActions = loaded.intent.exceptions.filter(a => a !== "work-machine" && a !== "protected-paths");
    if (request) await asked(loaded, request, "the approved request includes reserved action(s) (" + reservedActions.join(", ") + ") that require separate approval before merging.", "PR #" + pr + " is paused until you approve or reject those reserved action(s).", "release").then(id => approved(id, request, undefined, [legacyReservedDecision(loaded.intent, pr, head), legacyShortReservedDecision(loaded.intent, pr, head)])).catch(error => {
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
    const f = await io.forge();
    if (f.forge === "gitea") {
      const bp = await io.giteaApi("branch_protections/main", { tolerate: personal ? "protection" : undefined });
      if (!bp || !bp.enable_status_check) {
        if (personal) return null;
        throw Error("Configure required full CI on main before landing");
      }
      const names: string[] = (bp.status_check_contexts || []).filter((name: string) => name !== "land/reviewed");
      if (!names.length) {
        if (personal) return null;
        throw Error("Configure required full CI on main before landing");
      }
      return { names, strict: true };
    }
    const endpoint = "repos/" + p.repo + "/branches/main/protection/required_status_checks";
    const response = await run("gh", ["api", endpoint], "", personal ? "protection" : undefined);
    const required = JSON.parse(response);
    if (personal && required === null) return null;
    const names: string[] = required.contexts.filter((name: string) => name !== "land/reviewed");
    if (!names.length) throw Error("Configure required full CI on main before landing");
    return { names, strict: required.strict === true };
  };
  const checkRuns = async (head: string) => {
    if ((await io.forge()).forge === "gitea") return [];
    const pages = await api("commits/" + head + "/check-runs?filter=latest&per_page=100", "--paginate", "--slurp");
    return pages.flatMap((page: any) => page.check_runs);
  };
  const expectsChecks = async (integration: boolean) => {
    if (integration) {
      const declared = await run("python3", ["-IB", "-c",
        `import runpy, sys
rows = runpy.run_path(sys.argv[1])["repos"]().values()
print(any(row and row.get("github") == sys.argv[2] and row.get("no_ci") is True for row in rows))`,
        path.join(home, ".local/bin/ci-main-status"), p.repo]);
      if (declared.trim() !== "True") return true;
    }
    const endpoint = "repos/" + p.repo + "/actions/workflows?per_page=100";
    const pages = JSON.parse(await run("gh", ["api", endpoint, "--paginate", "--slurp"], "", integration ? undefined : "workflows"));
    if (!integration && pages === null) return false;
    const workflows = pages.flatMap((page: any) => page.workflows);
    if (integration) {
      const states = ["active", "deleted", "disabled_fork", "disabled_inactivity", "disabled_manually"];
      if (!pages.length || pages.some((page: any) => page.total_count !== workflows.length || !Array.isArray(page.workflows))
          || workflows.some((w: any) => !states.includes(w.state))) throw Error("Incomplete GitHub Actions workflow list");
    }
    return workflows.some((w: any) => w.state === "active");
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
      results.push({ name: "commit status " + status.context, state: status.state || status.status });
    }
    return results;
  };
  // With no time to wait, tests that have not ended are a refusal. A `red` refusal says that they failed.
  const ci = async (target: Pin, required: Protection, pins: Pin[], wait = Number(process.env.MERGE_GATE_WAIT_MS) || 30 * 60_000) => {
    const started = Date.now();
    const deadline = started + wait;
    const giteaIntegrationDeadline = Math.min(deadline, started + (Number(process.env.MERGE_GATE_GITEA_INTEGRATION_WAIT_MS) || 30_000));
    const poll = Number(process.env.MERGE_GATE_POLL_MS) || 15_000;
    // A new integration head can look green before any jobs have registered.
    // Only the names carry over from the source PRs, never their results.
    const integration = !required && !pins.some(pin => pin.pr === target.pr);
    let checksExpected: boolean | undefined;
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
      const f = await io.forge();
      if (!required) {
        const missing = new Set(expected);
        const results = await signals(target.head, runs);
        for (const { name, state, optional } of results) {
          missing.delete(name);
          if (optional && !expected.has(name)) continue;
          if (state === "pending") pending.push(name);
          else if (state !== "success") throw failed("Failed " + name);
        }
        pending.push(...missing);
        if (f.forge === "gitea") {
          if (!pending.length) {
            const gate = await new Promise<{ ok: boolean; out: string }>(resolve => {
              execFile(path.join(home, ".local/bin/ci-main-status"), ["--merge-gate", f.repoArg, "--pr", String(target.pr)],
                { cwd: p.projectPath, env: process.env, encoding: "utf8" },
                (err, stdout, stderr) => resolve({ ok: !err, out: ((stdout || "") + " " + (stderr || "")).trim() }));
            });
            if (gate.ok) return;
            const noEvidence = /\bno evidence\b/i.test(gate.out);
            const testFailed = /\bexit not 0\b|Gitea commit status (?:failure|error)/i.test(gate.out) || results.some(r => r.state === "failure" || r.state === "error");
            if (noEvidence && integration && !results.length && Date.now() >= giteaIntegrationDeadline) {
              throw Object.assign(Error("No Gitea commit status or kgate receipt for combined commit " + target.head + "; rebase onto main and run kgate, or land one up-to-date PR at a time."), { red: false });
            }
            if (noEvidence && Date.now() < deadline) {
              pending.push("Gitea merge gate");
            } else {
              throw Object.assign(Error("Gitea merge gate failed for #" + target.pr + " on " + target.head + (gate.out ? ": " + gate.out.slice(0, 200) : "")), { red: testFailed });
            }
          }
        } else if (!results.length && !expected.size) {
          checksExpected ??= await expectsChecks(integration);
          if (checksExpected) pending.push(integration ? "integration CI" : "GitHub Actions checks");
        }
      }
      for (const name of required?.names ?? []) {
        if (f.forge === "gitea") {
          const results = await signals(target.head, []);
          const found = results.find(r => r.name === "commit status " + name);
          if (!found || found.state === "pending") pending.push(name);
          else if (found.state !== "success") throw failed("Require successful Gitea status " + name + " on " + target.head);
          continue;
        }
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
        if (f.forge === "gitea" && required) {
          await run(path.join(home, ".local/bin/ci-main-status"), ["--merge-gate", f.repoArg, "--pr", String(target.pr)])
            .catch(err => { throw Object.assign(Error("Gitea merge gate failed for #" + target.pr + " on " + target.head + ": " + String(err?.message || err)), { red: false }); });
        }
        return;
      }
      if (Date.now() >= deadline) throw Error((wait ? "Timed out waiting for " : "Not finished yet: ") + pending.join(", ") + " on " + target.head);
      await timers.setTimeout(poll);
    }
  };
  const compose = async (pins: Pin[], required: Protection, overrideBase?: string): Promise<Combined> => {
    const base = await current();
    if ((await io.forge()).forge === "gitea") {
      await git("fetch", "--no-tags", "origin", "refs/heads/main");
      await git("cat-file", "-e", base + "^{commit}");
    } else {
      await git("fetch", "--no-tags", "origin", base);
    }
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
    const f = await io.forge();
    const open = (await api("pulls?state=open&per_page=100", "--paginate", "--slurp")).flat();
    for (const info of open.toSorted((a: any, b: any) => a.number - b.number)) {
      try { pins.push(io.toPin(info, f.forge === "gitea")); } catch (error) { leave(info.number, error as Error); }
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
