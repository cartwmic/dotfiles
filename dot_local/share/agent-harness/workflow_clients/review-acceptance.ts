// The one rule for whether a change record's review evidence is trusted. Pure: no imports and only `export function`, so the T3 loader and
// tests/t3-workflows/ts_loader.js both load it as it is. merge-gate.ts calls acceptReviews before it accepts a record.
// Every reviewer must pass. A failed review is fixed in a new review round; the builder never clears its own findings.


const HEX40 = /^[0-9a-f]{40}$/i;
const HEX64 = /^[a-f0-9]{64}$/;
const ORIGIN_TEXT = ["run", "workflow", "runId", "stage", "threadId", "providerInstanceId", "executedModel", "family"];
const ORIGIN_HEX = ["head", "tree", "base"];

/** The slug a run's finding references start with. The same rule as change.ts slugify. */
export function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "run";
}

/**
 * Accept or refuse a change record's review evidence. Every reviewer must have passed: a failed review is never cleared by the builder. It is fixed in a
 * new review round or the run stops at a human card. A record must name its run, head, round and full roster; every vote must be explicit and unblocked
 * with its findings and count. A record that carries `triage` is refused.
 */
export function acceptReviews(rec: unknown): { ok: boolean; reason: string } {
  const r = plain(rec);
  if (!r) return refuse("change record is not an object");
  if (!Array.isArray(r.reviews) || r.reviews.length === 0) return refuse("change record holds no reviews");
  const reviews: any[] = r.reviews;
  const notPassed = reviews
    .filter((v) => plain(v) === null || v.verdict !== "pass")
    .map((v) => (plain(v) ? `${String(v.name ?? "?")}${v.why ? ` (${String(v.why).slice(0, 200)})` : ""}` : "?"));
  if (notPassed.length > 0) return refuse(`reviewer(s) did not pass: ${notPassed.join(", ")}`);
  if (r.triageSchema !== 1) return refuse("triageSchema is not 1");
  if (r.triage !== undefined && r.triage !== null) return refuse("the record carries triage: a finding is fixed in a new review round, not cleared by the builder");
  if (!nonblank(r.name)) return refuse("the run has no name");
  if (typeof r.head !== "string" || !HEX40.test(r.head)) return refuse("head is not a full 40-hex commit");
  const round = r.reviewRound;
  if (!Number.isInteger(round) || round < 1) return refuse("reviewRound is not a positive integer");
  const roster = r.expectedReviewers;
  if (!Array.isArray(roster) || roster.length === 0 || !roster.every(nonblank)) return refuse("expectedReviewers is missing or has a blank name");
  if (new Set(roster.map((n: string) => n.trim())).size !== roster.length) return refuse("expectedReviewers repeats a name");
  if (reviews.some((v) => plain(v) === null || !nonblank(v.name))) return refuse("a review has no reviewer name");
  const names = reviews.map((v) => v.name as string);
  if (new Set(names.map((n) => n.trim())).size !== names.length) return refuse("a reviewer appears twice");
  if (JSON.stringify([...roster].sort()) !== JSON.stringify([...names].sort())) {
    return refuse(`reviews do not match the roster: expected ${[...roster].sort().join(", ")}; got ${[...names].sort().join(", ")}`);
  }
  for (const v of reviews) {
    if (v.failed !== false) return refuse(`${v.name}: failed must be false`);
    if (v.invalidDeferral !== false) return refuse(`${v.name}: invalidDeferral must be false`);
    if (!Array.isArray(v.findings) || v.findings.length > 0) return refuse(`${v.name}: a pass carries findings`);
    if (v.findingCount !== 0) return refuse(`${v.name}: findingCount ${JSON.stringify(v.findingCount)} does not match 0 findings`);
  }
  return accept("all reviewers passed");
}

// Read the agent step from workflow show and the job from a separate t3_thread_read.
// The host supplies the assignment, its Git target, model mapping and digest function.
// A match proves where the result came from. validateOrigins still checks independence.
export function resolveJobOrigin(input: unknown, sha256: (text: string) => string): {
  ok: boolean; reason: string; origin?: Record<string, unknown>;
} {
  return matchJobOrigin(input, sha256);
}

function matchJobOrigin(input: unknown, sha256: (text: string) => string): {
  ok: boolean; reason: string; origin?: Record<string, unknown>;
} {
  const i = plain(input);
  const target = plain(i?.target);
  const a = plain(i?.assignment);
  const journal = plain(i?.journal);
  const run = plain(journal?.run);
  const thread = plain(i?.threadRead?.thread);
  const jobs = i?.threadRead?.recentRuns;
  if (!target || !a || !run || !thread || !Array.isArray(journal.steps) || !Array.isArray(jobs)) {
    return refuse("missing assignment, workflow journal or thread read");
  }
  if (!exactText(target.run) || !exactText(target.workflow) || run.runId !== target.workflow || run.workflow !== "change"
      || (run.result != null && run.result.name !== target.run)) return refuse("wrong workflow run");
  if (!Number.isSafeInteger(target.round) || target.round < 1) return refuse("invalid review round");
  for (const key of ["run", "workflow", "round", ...ORIGIN_HEX]) {
    if (a[key] !== target[key]) return refuse("assignment is for another " + key);
  }
  for (const key of ORIGIN_HEX) {
    if (typeof target[key] !== "string" || !HEX40.test(target[key])) return refuse("invalid target " + key);
  }
  // Git supplies the tree of the reviewed commit. The workflow journals the base
  // and the head for each repair. Adoption pins both in its precondition step.
  if (!Number.isSafeInteger(a.fixRounds) || a.fixRounds < 0) return refuse("missing repair round");
  const suffix = a.fixRounds ? "-f" + a.fixRounds : "";
  const pins = journal.steps.filter((s: any) => s?.name === "check-worktree-preconditions" || s?.name === "check-adopt-preconditions");
  if (pins.length !== 1 || pins[0].kind !== "step" || pins[0].status !== "completed" || pins[0].result?.ok !== true
      || pins[0].result.baseSha !== target.base) return refuse("wrong or missing journal base");
  const adopt = pins[0].name === "check-adopt-preconditions";
  const commits = journal.steps.filter((s: any) => s?.name === "commit-work" + suffix);
  const pin = adopt ? pins[0] : commits.length === 1 ? commits[0] : null;
  if (pin?.kind !== "step" || pin.status !== "completed" || pin.result?.ok !== true
      || (adopt ? pin.result.pinnedHead : pin.result.head) !== target.head) return refuse("wrong or missing journal head");
  if (!exactText(a.stage) || a.role !== "judge" || typeof a.blind !== "boolean") {
    return refuse("missing stage or review role");
  }
  const steps = journal.steps.filter((s: any) => s?.name === a.stage);
  if (steps.length !== 1) return refuse("missing or ambiguous workflow step");
  const step = steps[0];
  if (step.kind !== "agent" || step.status !== "completed" || !Number.isSafeInteger(step.attempts)
      || step.attempts < 1 || step.attempts !== a.attempt) return refuse("incomplete or stale workflow attempt");
  if (!exactText(step.threadId) || step.threadId !== thread.threadId) return refuse("wrong execution thread");

  // Job ordinal counts runs in a thread. It is independent of the workflow retry count.
  // A truncated history cannot establish a unique match.
  if (thread.runCount !== jobs.length || jobs.some((j: any) => !plain(j))) return refuse("incomplete job history");
  const time = (value: unknown) => typeof value === "string" ? Date.parse(value) : NaN;
  const start = time(step.startedAt);
  const end = time(step.endedAt);
  const matches = jobs.filter((j: any) => j?.status === "completed" && start <= time(j.startedAt)
    && time(j.startedAt) <= time(j.completedAt) && time(j.completedAt) <= end);
  if (matches.length !== 1) return refuse("missing or ambiguous completed job within workflow step");
  const job = matches[0];
  if (!exactText(job.runId) || job.runId === run.runId || job.runId === target.run) return refuse("invalid job runId");
  if (!exactText(job.providerInstanceId) || job.providerInstanceId !== thread.providerInstanceId) return refuse("wrong provider instance");
  if (!exactText(job.executedModel)) return refuse("missing executedModel");
  const families = Array.isArray(i.familyByModel)
    ? i.familyByModel.filter((m: any) => m?.executedModel === job.executedModel) : [];
  if (families.length !== 1 || !exactText(families[0].family)) return refuse("unknown or ambiguous executed model family");

  const result = step.result;
  if (!exactText(a.reviewer)) return refuse("missing reviewer assignment");
  const slot = "diff-review-" + a.reviewer;
  if (a.stage !== slot + suffix) return refuse("wrong reviewer stage");
  const rounds = journal.steps.filter((s: any) => s?.kind === "agent" && time(s.startedAt) <= start
    && typeof s.name === "string" && s.name.startsWith(slot) && /^(?:-f[1-9][0-9]*)?$/.test(s.name.slice(slot.length)));
  if (rounds.length !== target.round || !(time(pin.endedAt) <= start)) return refuse("wrong review round or stale commit");
  if (!plain(result) || result.verdict !== "pass" || result.failed || result.invalidDeferral
      || (adopt ? result.findings !== "" : !Array.isArray(result.findings) || result.findings.length !== 0)
      || !Array.isArray(result.deferrals)) return refuse("no clean structured review vote");
  if (result.deferrals.length) {
    const checks = journal.steps.filter((s: any) => s?.name === "check-review-deferrals" + suffix);
    const check = checks[0];
    if (checks.length !== 1 || check.kind !== "step" || check.status !== "completed"
        || !(end <= time(check.startedAt))) return refuse("missing deferral check for this review");
    let checked;
    try { checked = JSON.parse(check.result.json); } catch { return refuse("unreadable deferral check"); }
    const votes = Array.isArray(checked?.reviews) ? checked.reviews.filter((v: any) => v?.name === a.reviewer) : [];
    const vote = votes[0];
    if (!Array.isArray(checked?.unverified) || checked.unverified.length || votes.length !== 1
        || vote.verdict !== "pass" || vote.failed !== false || vote.invalidDeferral
        || vote.voteSource?.stage !== step.name || vote.voteSource.threadId !== step.threadId
        || vote.voteSource.output_sha256 !== a.output_sha256) return refuse("deferrals were not verified for this vote");
  }
  if (typeof sha256 !== "function") return refuse("missing result digest function");
  const digest = sha256(JSON.stringify(result));
  if (typeof digest !== "string" || !HEX64.test(digest) || digest !== a.output_sha256) return refuse("workflow result changed");
  return {
    ok: true, reason: "matched completed T3 job to workflow step",
    origin: {
      run: target.run, workflow: target.workflow, round: target.round,
      head: target.head, tree: target.tree, base: target.base,
      stage: step.name, role: a.role, blind: a.blind, attempt: step.attempts,
      runId: job.runId, threadId: thread.threadId, providerInstanceId: job.providerInstanceId,
      executedModel: job.executedModel, family: families[0].family, output_sha256: digest,
    },
  };
}

// Match clean votes against the original T3 assignments, journal and jobs.
// Both callers supply independent Git pins and a host model mapping. An ordinary
// review has no blind assignment and cannot grant quorum on its own.
export function resolveReviewVotes(
  record: unknown,
  target: unknown,
  jobs: unknown,
  familyByModel: unknown,
  phase: unknown,
  sha256: (text: string) => string,
): { ok: boolean; reason: string; origins?: Array<Record<string, unknown>> } {
  const r = plain(record);
  const t = plain(target);
  const j = plain(jobs);
  const journal = plain(j?.journal);
  const run = plain(journal?.run);
  if (!r || !t || !exactText(t.run) || !exactText(t.workflow) || j?.ok !== true || !run || !Array.isArray(journal.steps)
      || !Array.isArray(journal.reviewers) || !Array.isArray(j.reads)) {
    return refuse("review votes are missing a record, target or review jobs");
  }
  const result = plain(run.result);
  if (phase === "write") {
    if (run.status !== "running" || run.result !== null) return refuse("the change run is not in progress");
  } else if (phase === "completed") {
    if (run.status !== "completed" || !exactText(result?.name) || result.name !== t.run || result.outcome !== "completed") {
      return refuse("the change run is not completed with this result");
    }
  } else {
    return refuse("unknown review phase");
  }

  // acceptReviews checks the record's structure and each verdict against its findings. With no evidence it accepts only an all-pass record.
  if (r.outcome !== "completed" || !acceptReviews(r).ok) return refuse("the record is not a complete review record");
  const reviews: any[] = r.reviews;
  if (reviews.some((v) => plain(v)?.verdict !== "pass")) return refuse("a review did not pass");
  if (r.name !== t.run || r.workflowId !== t.workflow || r.head !== t.head || r.tree !== t.tree || r.baseSha !== t.base || r.reviewRound !== t.round) {
    return refuse("the record is for another run, workflow, head, tree, base or round");
  }
  const fixRounds = r.reviewFixRounds;
  const kind = plain(r.reviewSource)?.kind;
  if (!Number.isSafeInteger(fixRounds) || fixRounds < 0 || fixRounds !== r.fixRounds || (kind !== "full" && kind !== "adopt")) {
    return refuse("the record's repair round or review source is not valid");
  }
  const precondition = kind === "adopt" ? "check-adopt-preconditions" : "check-worktree-preconditions";
  if (journal.steps.filter((s: any) => s?.name === precondition).length !== 1) {
    return refuse("the journal precondition does not match the review source");
  }

  const roster: any[] = journal.reviewers;
  if (JSON.stringify(roster.map((x: any) => x?.name).sort()) !== JSON.stringify([...r.expectedReviewers].sort())) {
    return refuse("the record's reviewers do not match the journal roster");
  }
  if (j.reads.length !== roster.length) return refuse("the review reads do not match the roster");

  const suffix = fixRounds > 0 ? `-f${fixRounds}` : "";
  const origins: Array<Record<string, unknown>> = [];
  const runIds = new Set<unknown>();
  const threadIds = new Set<unknown>();
  const stages = new Set<string>();
  for (const reviewer of roster) {
    const stage = `diff-review-${reviewer.name}${suffix}`;
    const vote = reviews.find((v) => v.name === reviewer.name);
    const pin = plain(vote?.voteSource);
    const steps = journal.steps.filter((s: any) => s?.name === stage);
    const reads = j.reads.filter((x: any) => x?.stage === stage);
    if (!pin || pin.stage !== stage || steps.length !== 1 || reads.length !== 1 || pin.threadId !== steps[0].threadId) {
      return refuse("a review vote is not pinned to its journal stage and thread");
    }
    const assignment = {
      run: t.run, workflow: t.workflow, round: t.round, head: t.head, tree: t.tree, base: t.base,
      fixRounds, stage, role: "judge", reviewer: reviewer.name, blind: false,
      attempt: steps[0].attempts, output_sha256: pin.output_sha256,
    };
    const resolved = resolveJobOrigin({ target: t, assignment, journal, threadRead: reads[0].threadRead, familyByModel }, sha256);
    if (!resolved.ok || !resolved.origin) return refuse(resolved.reason);
    const origin = resolved.origin;
    if (origin.providerInstanceId !== reviewer.instanceId) return refuse("a review ran on another provider instance than its reviewer's");
    // Findings are empty on both sides: resolveJobOrigin requires an empty journal result, and acceptReviews an empty pass in the record.
    const raw = steps[0].result;
    const notes = kind === "adopt" ? "" : raw.notes;
    if (typeof notes !== "string" || vote.notes !== notes.trim()) return refuse("a recorded review note does not match its original review");
    if (runIds.has(origin.runId) || threadIds.has(origin.threadId) || stages.has(stage)) return refuse("two reviewers share a job, thread or stage");
    runIds.add(origin.runId);
    threadIds.add(origin.threadId);
    stages.add(stage);
    origins.push(origin);
  }
  return { ok: true, reason: "recorded review votes match the workflow journal", origins };
}

export function reviewJobStatus(result: { ok: boolean; reason: string }) {
  if (result.ok) return "pass";
  return result.reason.startsWith("execution-failure:") ? "execution-failure" : "refused";
}

// Called after structural validation. The completed reader requires the
// independent tree recorded by the writer after resolving the reviewed commit.
export function checkCleanJobs(
  r: any, phase: "write" | "completed", read: (workflow: string, stages: string[]) => Promise<any>,
  sha256: (text: string) => string,
): Promise<{ ok: boolean; reason: string }> {
  return (async () => {
    if (!exactText(r.workflowId) || !Array.isArray(r.reviews) || !r.reviews.every((v: any) => exactText(v?.voteSource?.stage))) {
      return refuse("missing native review job pins");
    }
    const data = await read(r.workflowId, r.reviews.map((v: any) => v.voteSource.stage));
    if (!data?.ok) return refuse(data?.reason || "execution-failure: review job read failed");
    const target = { run: r.name, workflow: r.workflowId, head: r.head, tree: r.tree, base: r.baseSha, round: r.reviewRound };
    if (phase === "completed") {
      const writes = data.journal.steps.filter((s: any) => s.name === "write-change-record");
      const write = writes[0];
      if (writes.length !== 1 || write.kind !== "step" || write.status !== "completed"
          || write.result?.ok !== true || write.result.tree !== target.tree) return refuse("the recorded tree differs from the writer's tree");
    }
    return resolveReviewVotes(r, target, data, data.familyByModel, phase, sha256);
  })().catch(() => refuse("execution-failure: could not resolve clean review jobs"));
}

function accept(reason: string): { ok: boolean; reason: string } {
  return { ok: true, reason };
}

function refuse(reason: string): { ok: boolean; reason: string } {
  return { ok: false, reason };
}

function nonblank(v: unknown): boolean {
  return typeof v === "string" && v.trim() !== "";
}

// Nonblank and already trimmed, so a value cannot pass here and fail validateOrigins for whitespace.
function exactText(v: unknown): boolean {
  return typeof v === "string" && v.trim() !== "" && v === v.trim();
}

function plain(v: unknown): any {
  return v !== null && typeof v === "object" && !Array.isArray(v) ? v : null;
}

/**
 * Whether every expected reviewer gave exactly one usable reply: the execution-completeness check for one review round. Pure: no I/O, it never
 * mutates its inputs and it never throws on plain data. Consumers are the review stages and #1810, which call it before they count a round.
 * It makes no verdict decision: a genuine negative review with `failed: false` is a reply, not a failure. The caller decodes each stage result and
 * sets `failed`; the helper never builds the expected list from the replies and never infers completion from their count, empty responses or a
 * missing flag.
 *
 * Inputs: `expectedNames` is the run's seat-snapshot reviewer names. `replies` holds one already-decoded result per entry, `{ name, failed }`, where
 * `failed` is the caller's value; other fields are ignored.
 * Rules:
 * 1. An invalid expected list (not an array, empty, or an entry that is not a string or is blank after trim) returns
 *    { ok: false, missing: [], duplicate: [], unexpected: [], failed: [] } whatever the replies are.
 * 2. Names match exactly. trim() is used only to test for a blank name.
 * 3. A name repeated in the expected list goes into `duplicate`; the rest of the check runs on the unique names.
 * 4. A reply that is not a non-null object, or whose name is not a nonblank string, goes into `unexpected` as the positional marker `reply[<i>]`,
 *    where i is its index in the replies. It satisfies no name and its `failed` is not read. A valid reply named `reply[<i>]` and such a marker
 *    become one entry, because every list holds unique names.
 * 5. A valid reply name repeated among the replies goes into `duplicate`.
 * 6. `missing`: the unique expected names that no valid reply carries.
 * 7. `unexpected`: the valid reply names that are not expected, plus the markers of rule 4.
 * 8. `failed`: each valid reply name, expected or not, with at least one reply whose `failed` is not the boolean false.
 * 9. `ok` is true only when the expected list is valid and all four lists are empty.
 * Every list is unique and sorted with the default sort (code-unit order). Lookups use Map and Set only, so names such as `constructor` are plain names.
 * Consumers: a stage calls this for its roster; the roster is the one the run saved, not one the replies imply.
 */
export function rosterRoundCheck(
  replies: ReadonlyArray<{ name: string; failed?: unknown }>,
  expectedNames: readonly string[],
): { ok: boolean; missing: string[]; duplicate: string[]; unexpected: string[]; failed: string[] } {
  const orderNames = (names: Iterable<string>): string[] => [...names].sort();
  if (!Array.isArray(expectedNames) || expectedNames.length === 0 || expectedNames.some((n) => typeof n !== "string" || n.trim() === "")) {
    return { ok: false, missing: [], duplicate: [], unexpected: [], failed: [] };
  }
  const expected = new Set<string>();
  const duplicateNames = new Set<string>();
  for (const name of expectedNames) {
    if (expected.has(name)) duplicateNames.add(name);
    expected.add(name);
  }
  const seen = new Map<string, number>();
  const failedBy = new Map<string, boolean>();
  const unexpectedNames = new Set<string>();
  const replyList: unknown[] = Array.isArray(replies) ? replies : [];
  for (let i = 0; i < replyList.length; i++) {
    const reply: any = replyList[i];
    const name = reply !== null && typeof reply === "object" && typeof reply.name === "string" && reply.name.trim() !== "" ? reply.name : null;
    if (name === null) {
      unexpectedNames.add(`reply[${i}]`);
      continue;
    }
    const count = seen.get(name) ?? 0;
    if (count > 0) duplicateNames.add(name);
    seen.set(name, count + 1);
    if (!expected.has(name)) unexpectedNames.add(name);
    failedBy.set(name, (failedBy.get(name) ?? false) || reply.failed !== false);
  }
  const missing = new Set<string>();
  for (const name of expectedNames) if (!seen.has(name)) missing.add(name);
  const failedNames = [...failedBy.keys()].filter((name) => failedBy.get(name) === true);
  const result = {
    missing: orderNames(missing),
    duplicate: orderNames(duplicateNames),
    unexpected: orderNames(unexpectedNames),
    failed: orderNames(failedNames),
  };
  const ok = result.missing.length === 0 && result.duplicate.length === 0 && result.unexpected.length === 0 && result.failed.length === 0;
  return { ok, ...result };
}
