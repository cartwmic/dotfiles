// Manual T3 workflow, started by `agent-cases run` and by the review workflow. It runs the cases of agents on real situations they once got wrong,
// grades the answers and tells the thread that started it. Nothing waits for it. See docs/agent-cases.md.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fill, report } from "../../.local/share/agent-harness/agent_cases/cases.ts";
import type { Answer } from "../../.local/share/agent-harness/agent_cases/cases.ts";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { askClaude, byClaude, caseRows, gradeAndLog, makeCopy, planCases } from "../../.local/share/agent-harness/workflow_clients/agent-cases.ts";
import type { Job, Plan } from "../../.local/share/agent-harness/workflow_clients/agent-cases.ts";
import { endNoticeOnce, readThreadId, safeWorkflowRow } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { steps } from "../../.local/share/agent-harness/workflow_clients/land-io.ts";

const { workflow, agent } = T3;
type Payload = { why: string; repo?: string; base?: string; head?: string; agent?: string; allModels?: boolean; case?: string; tries?: number; pr?: number; project?: string; notifyThreadId?: string };

// The copies of one run. The name does not say what they are for, because the agent sees it.
const copies = (runId: string) => path.join(os.tmpdir(), "work-" + runId.replace(/[^\w-]/g, "-"));

async function finish(p: Payload, runId: string, outcome: string, text: string) {
  fs.rmSync(copies(runId), { recursive: true, force: true });
  const { threadId, source } = readThreadId(p.notifyThreadId);
  const about = p.pr ? p.repo + "#" + p.pr : p.base ? p.repo + " " + p.base.slice(0, 9) + " to " + p.head!.slice(0, 9) : "main";
  await endNoticeOnce(runCommand, "agent-cases", runId, { run: runId, threadId, threadSource: source },
    { outcome, message: "[agent-cases, " + about + "] " + outcome + "\n" + text });
}

workflow("agent-cases", {
  version: 1,
  payload: Schema.Struct({
    why: Schema.String, repo: Schema.optionalKey(Schema.String), base: Schema.optionalKey(Schema.String), head: Schema.optionalKey(Schema.String),
    agent: Schema.optionalKey(Schema.String), allModels: Schema.optionalKey(Schema.Boolean), case: Schema.optionalKey(Schema.String), tries: Schema.optionalKey(Schema.Number), pr: Schema.optionalKey(Schema.Number),
    project: Schema.optionalKey(Schema.String), notifyThreadId: Schema.optionalKey(Schema.String),
  }),
  returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
  onEnd: Effect.fn(function* (p: Payload, end: { id?: string; outcome?: string; reason?: string }) {
    if (end.outcome === "cancelled" || end.outcome === "failed") {
      yield* Effect.promise(async () => {
        const reason = end.reason || "the run did not end";
        safeWorkflowRow({ workflow: "agent-cases", run: end.id ?? "unknown", stage: "result", outcome: end.outcome, reason });
        await finish(p, end.id ?? "", end.outcome!, reason + ". The answers so far are kept.");
      });
    }
  }),
}, Effect.fn(function* (p: Payload, run: { id: string }) {
  const from = { run: run.id, why: p.why, ...(p.pr && { pr: p.pr }) };
  // Each try of a case has its own row already.
  const log = (stage: string, outcome: string, start: number, extra = {}) => {
    if (stage !== "case" || outcome !== "ok") safeWorkflowRow({ workflow: "agent-cases", ...from, stage, outcome, duration_ms: Date.now() - start, ...extra });
  };
  const attempt = steps(T3, { Effect, Schema }, log);
  const planned = yield* attempt("plan", "plan", () => planCases({ repo: p.repo, base: p.base, head: p.head, agent: p.agent, allModels: p.allModels, case: p.case, tries: p.tries }));
  const { entries, jobs, problems }: Plan = planned.value ?? { entries: [], jobs: [], problems: [planned.reason!] };

  const claude = (job: Job, name: string, place: string) => attempt(name, "case", async () => {
    const start = Date.now(), folder = job.tools === "read" ? path.join(copies(run.id), place) : "";
    let answer: Answer = { answer: "", cost: null, steps: null }, failed: unknown;
    try {
      if (folder) await makeCopy(job.repo, job.at!, folder);
      answer = await askClaude({ ...job, prompt: folder ? fill(job.prompt, "repo", folder) : job.prompt }, folder);
    } catch (error) { failed = error; }         // it counts as no answer
    if (folder) fs.rmSync(folder, { recursive: true, force: true });
    await gradeAndLog(job, from, start, answer);
    if (failed) throw failed;
  });
  // Another model reads through T3, in plan mode as in review.ts. T3 says no cost and no steps.
  const throughT3 = (job: Job, name: string, place: string) => Effect.gen(function* () {
    const folder = path.join(copies(run.id), place);
    const copied = yield* attempt("copy-" + name, "copy", async () => { await makeCopy(job.repo, job.at!, folder); return Date.now(); });
    // The agent starts in the copy, not in the project's folder, where the later repair could be read.
    const tried = copied.reason ? null : yield* agent.try(name, { project: p.project, workspace: { type: "existing_worktree", worktreePath: folder },
      interactionMode: "plan", model: job.model, title: "Work " + place,
      brief: fill(job.prompt, "repo", folder), returns: Schema.Struct({ answer: Schema.String }), timeout: "20 minutes" });
    yield* attempt("grade-" + name, "case", async () => {
      fs.rmSync(folder, { recursive: true, force: true });
      await gradeAndLog(job, from, copied.value ?? Date.now(), { answer: tried?.outcome === "done" ? tried.value.answer : "", cost: null, steps: null });
    });
  });
  yield* Effect.all(jobs.flatMap((job, n) => Array.from({ length: job.runs }, (_, i) => {
    const name = [job.agent, job.id, job.key.slice(0, 8), i + 1].join("-");
    // The agent can see its folder and its title, so they say nothing about the case.
    const place = (n + 1) + "-" + (i + 1);
    return byClaude(job) ? claude(job, name, place) : throughT3(job, name, place);
  })), { concurrency: 6 });

  const outcome = planned.reason ? "failed" : "done";
  const ended = yield* attempt("finish", "finish", async () => {
    const summary = report(entries, caseRows(), run.id, problems);
    log("result", outcome, Date.now(), { problems });
    await finish(p, run.id, outcome, summary);
    return summary;
  });
  return { outcome, summary: ended.value ?? ended.reason! };
}));
