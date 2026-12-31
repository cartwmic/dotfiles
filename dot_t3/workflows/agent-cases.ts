// T3 workflow, started by `agent-cases run`: by hand, or every morning by the job that makes the page of repeated failures. It asks agents the real
// situations they once got wrong, grades the answers, and tells the thread that started it; a daily run tells only what got worse. See docs/agent-cases.md.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { changes, complete, current, fill, heldNow, report, shown, tally } from "../../.local/share/agent-harness/agent_cases/cases.ts";
import type { Answer } from "../../.local/share/agent-harness/agent_cases/cases.ts";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { askClaude, byClaude, caseRows, checkGradingKey, gradeAndLog, makeCopy, planCases } from "../../.local/share/agent-harness/workflow_clients/agent-cases.ts";
import type { Job, Plan } from "../../.local/share/agent-harness/workflow_clients/agent-cases.ts";
import { endNoticeOnce, jobAt, readThreadId, safeWorkflowRow } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { steps } from "../../.local/share/agent-harness/workflow_clients/land-io.ts";

const { workflow, agent } = T3;
type Payload = { why: string; repo?: string; base?: string; head?: string; agent?: string; allModels?: boolean; project?: string; notifyThreadId?: string; askedAt?: string };

// The copies of one run. The name does not say what they are for, because the agent sees it.
const copies = (runId: string) => path.join(os.tmpdir(), "work-" + runId.replace(/[^\w-]/g, "-"));

async function finish(p: Payload, runId: string, outcome: string, text: string, alert = "") {
  fs.rmSync(copies(runId), { recursive: true, force: true });
  const daily = p.why === "daily";
  if (daily && outcome === "done" && !alert) return;
  const { threadId, source } = readThreadId(daily ? undefined : p.notifyThreadId);
  const about = p.base ? p.repo + " " + p.base.slice(0, 9) + " to " + p.head!.slice(0, 9) : "main";
  await endNoticeOnce(runCommand, "agent-cases", runId, { run: runId, threadId, threadSource: source, job: daily ? "checks" : jobAt(threadId, p.askedAt) },
    { outcome, message: alert + "[agent-cases, " + about + "] " + outcome + "\n" + text });
}

workflow("agent-cases", {
  version: 1,
  payload: Schema.Struct({
    why: Schema.String, repo: Schema.optionalKey(Schema.String), base: Schema.optionalKey(Schema.String), head: Schema.optionalKey(Schema.String),
    agent: Schema.optionalKey(Schema.String), allModels: Schema.optionalKey(Schema.Boolean),
    project: Schema.optionalKey(Schema.String), notifyThreadId: Schema.optionalKey(Schema.String), askedAt: Schema.optionalKey(Schema.String),
  }),
  returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
  onEnd: Effect.fn(function* (p: Payload, end: { id?: string; outcome?: string; reason?: string }) {
    if (end.outcome === "cancelled" || end.outcome === "failed") {
      yield* Effect.promise(async () => {
        const reason = end.reason || "the run did not end";
        safeWorkflowRow({ workflow: "agent-cases", run: end.id ?? "unknown", why: p.why, stage: "result", outcome: end.outcome, reason });
        await finish(p, end.id ?? "", end.outcome!, reason + ". The answers so far are kept.");
      });
    }
  }),
}, Effect.fn(function* (p: Payload, run: { id: string }) {
  const from = { run: run.id, why: p.why };
  // Each try of a case has its own row already.
  const log = (stage: string, outcome: string, start: number, extra = {}) => {
    if (stage !== "case" || outcome !== "ok") safeWorkflowRow({ workflow: "agent-cases", ...from, stage, outcome, duration_ms: Date.now() - start, ...extra });
  };
  const attempt = steps(T3, { Effect, Schema }, log);
  const planned = yield* attempt("plan", "plan", () => planCases({ repo: p.repo, base: p.base, head: p.head, agent: p.agent, allModels: p.allModels }));
  const { entries, jobs, problems }: Plan = planned.value ?? { entries: [], jobs: [], problems: [planned.reason!] };

  const claude = (job: Job, name: string, place: string) => attempt(name, "case", async () => {
    const start = Date.now(), folder = job.tools === "read" ? path.join(copies(run.id), place) : "";
    let answer: Answer = { answer: "", cost: null, steps: null }, failed: unknown;
    try {
      if (folder) await makeCopy(job.repo, job.at!, folder);
      answer = await askClaude({ ...job, prompt: folder ? fill(job.prompt, "repo", folder) : job.prompt }, folder);
    } catch (error) { failed = error; }         // it counts as no answer
    if (folder) fs.rmSync(folder, { recursive: true, force: true });
    const outOfCredit = await gradeAndLog(job, from, start, answer);
    if (failed) throw failed;
    return outOfCredit;
  });
  // Another model reads through T3, in plan mode as in review.ts. T3 says no cost and no steps.
  const throughT3 = (job: Job, name: string, place: string) => Effect.gen(function* () {
    const folder = path.join(copies(run.id), place);
    const copied = yield* attempt("copy-" + name, "copy", async () => { await makeCopy(job.repo, job.at!, folder); return Date.now(); });
    // The agent starts in the copy, not in the project's folder, where the later repair could be read.
    const tried = copied.reason ? null : yield* agent.try(name, { project: p.project, workspace: { type: "existing_worktree", worktreePath: folder },
      interactionMode: "plan", model: job.model, title: "Work " + place,
      brief: (/^Job: /m.test(job.prompt) ? "" : "Seat: Test reader\nJob: checks\n") + fill(job.prompt, "repo", folder), returns: Schema.Struct({ answer: Schema.String }), timeout: "20 minutes" });
    return yield* attempt("grade-" + name, "case", async () => {
      fs.rmSync(folder, { recursive: true, force: true });
      return gradeAndLog(job, from, copied.value ?? Date.now(), { answer: tried?.outcome === "done" ? tried.value.answer : "", cost: null, steps: null });
    });
  });
  const attempts = jobs.flatMap((job, n) => Array.from({ length: job.runs }, (_, i) => {
    const name = [job.agent, job.id, job.key.slice(0, 8), i + 1].join("-");
    // The agent can see its folder and its title, so they say nothing about the case.
    const place = (n + 1) + "-" + (i + 1);
    return byClaude(job) ? claude(job, name, place) : throughT3(job, name, place);
  }));
  const concurrency = 6;
  let stopped: string | undefined;
  for (let i = 0; i < attempts.length; i += concurrency) {
    const check = yield* attempt("check-key-" + i, "check-key", checkGradingKey);
    if (check.reason) {
      stopped = check.reason;
      break;
    }
    const batch = yield* Effect.all(attempts.slice(i, i + concurrency), { concurrency });
    if (batch.some(({ value }) => value === true)) break;
  }

  const ended = yield* attempt("finish", "finish", async () => {
    const rows = caseRows();
    const mine = rows.filter(row => row.run === run.id);
    const credit = stopped ?? mine.find(row => row.credit_issue)?.credit_issue;
    const outcome = planned.reason || (stopped && !mine.length) || (problems.length && !jobs.length) ? "failed" : problems.length || credit ? "incomplete" : "done";
    const graded = mine.filter(row => row.outcome === "right" || row.outcome === "wrong").length;
    const notice = credit ? (graded ? graded + " grades saved" : "no grades") + ", " + credit : "";
    const compared = credit ? entries.filter(entry => complete(entry, rows)) : entries;
    const summary = [notice, report(compared, rows, run.id, problems)].filter(Boolean).join("\n");
    const result = changes(entries, rows);
    log("result", outcome, Date.now(), { problems, ...(notice && { summary: notice }), ...result, ...(p.base ? { repair: true } : { held: heldNow(entries, rows) }) });
    let alert = "";
    if (p.why === "daily") {
      for (const move of result.moved) if (move.now * move.beforeTotal < move.before * move.nowTotal) {
        alert += `Worse: ${move.agent}, ${move.case}, ${move.model}: ${move.before}/${move.beforeTotal} → ${move.now}/${move.nowTotal} right.\n`;
      }
      for (const entry of entries) {
        if (!credit && !complete(entry, rows)) alert += `Incomplete: ${entry.agent}, ${entry.id}, ${entry.label}: ${shown(tally(current(entry, rows), entry.now))}. The next morning asks again.\n`;
      }
    }
    await finish(p, run.id, outcome, summary, alert);
    return { outcome, summary };
  });
  return ended.value ?? { outcome: "failed", summary: ended.reason! };
}));
