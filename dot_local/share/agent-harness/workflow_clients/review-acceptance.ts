// The one rule for whether a change record's review evidence is trusted. Pure: no imports and only `export function`, so the T3 loader and
// tests/t3-workflows/ts_loader.js both load it as it is. merge-gate.ts calls acceptReviews before it accepts a record.
// Ordinary and adopted diff reviews write the new evidence (findings, findingCount, failed, invalidDeferral, triage). A record without it is the legacy
// pass-only form and is refused. Both declines and follow-ups require host-resolved confirmation. The caller supplies its own repository bar.

const OUTCOMES = ["fixed", "declined", "follow-up", "unresolved"];
const DECLINE_TESTS = ["real", "useful", "maintainable"];
const ANSWER_KEYS = ["ref", "outcome", "test", "section", "scope", "reason", "check"];
const NEW_RECORD_KEYS = ["reviewRound", "triageSchema", "expectedReviewers", "triage", "triageHistory"];
const NEW_REVIEW_KEYS = ["findings", "findingCount", "failed", "invalidDeferral"];
const HEX40 = /^[0-9a-f]{40}$/i;
const HEX64 = /^[a-f0-9]{64}$/;
const ORIGIN_TEXT = ["run", "workflow", "runId", "stage", "threadId", "providerInstanceId", "executedModel", "family"];
const ORIGIN_HEX = ["head", "tree", "base"];

/** The slug a run's finding references start with. The same rule as change.ts slugify. */
export function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "run";
}

/** The reference of one finding: `<slug>:<head>:r<round>:<reviewer>:<i>`, with the head lowercased and i counted from 1. */
export function findingRef(slug: string, head: string, round: number, reviewer: string, i: number): string {
  return `${slug}:${String(head).toLowerCase()}:r${round}:${reviewer}:${i}`;
}

/**
 * Decide each reference once. Every reference needs exactly one valid answer: none missing, none extra, none repeated, in any reply order.
 * `clear` only when every answer is declined or follow-up. `mode` "assess" refuses `fixed`, because a read-only assessment cannot fix.
 * This checks proposals only. Every decision to leave a finding unfixed still needs independent confirmation.
 */
export function resolveDispositions(
  expectedRefs: string[],
  replies: unknown[],
  mode: string,
): { clear: boolean; unresolved: string[]; invalid: Array<{ ref: string; problem: string }>; counts: { fixed: number; declined: number; followUp: number; unresolved: number; invalid: number } } {
  const expected = new Set(expectedRefs);
  const byRef = new Map<string, unknown[]>();
  for (const reply of replies) {
    const ref = refOf(reply);
    byRef.set(ref, [...(byRef.get(ref) ?? []), reply]);
  }
  const invalid: Array<{ ref: string; problem: string }> = [];
  const answers = new Map<string, any>();
  for (const [ref, list] of byRef) {
    if (!expected.has(ref)) invalid.push({ ref, problem: "not a finding under review" });
    else if (list.length > 1) invalid.push({ ref, problem: `answered ${list.length} times` });
    else {
      const problem = answerProblem(list[0], mode);
      if (problem) invalid.push({ ref, problem });
      else answers.set(ref, plain(list[0]));
    }
  }
  for (const ref of expectedRefs) if (!byRef.has(ref)) invalid.push({ ref, problem: "no answer" });
  const counts = { fixed: 0, declined: 0, followUp: 0, unresolved: 0, invalid: invalid.length };
  const unresolved: string[] = [];
  for (const [ref, a] of answers) {
    if (a.outcome === "fixed") counts.fixed++;
    else if (a.outcome === "declined") counts.declined++;
    else if (a.outcome === "follow-up") counts.followUp++;
    else {
      counts.unresolved++;
      unresolved.push(ref);
    }
  }
  const clear = invalid.length === 0 && counts.fixed === 0 && counts.unresolved === 0;
  return { clear, unresolved, invalid, counts };
}

/**
 * Accept or refuse a change record's review evidence. A record with none of the new fields is the legacy pass-only form: it is refused, and a legacy
 * record with a failed vote names the reviewers that did not pass. A new record must name its run, head, round and full roster; every vote must be
 * explicit and unblocked with its original findings and count; an all-pass record carries no current triage; a record with a failed vote needs a
 * triage whose references match the independent findings exactly and clear by declines or follow-ups. Each proposal also needs a host-resolved
 * blind-judge confirmation in `evidence`. The caller resolves `bar` separately. Neither comes from `rec`.
 * An all-pass record is accepted here on its structure alone, with no origins. A caller that grants authority must also require origins.
 */
export function acceptReviews(rec: unknown, evidence?: unknown, bar?: unknown): { ok: boolean; reason: string; jobEvidenceIssue?: true } {
  const r = plain(rec);
  if (!r) return refuse("change record is not an object");
  if (!Array.isArray(r.reviews) || r.reviews.length === 0) return refuse("change record holds no reviews");
  const reviews: any[] = r.reviews;
  const isNew = NEW_RECORD_KEYS.some((k) => has(r, k)) || reviews.some((v) => plain(v) !== null && NEW_REVIEW_KEYS.some((k) => has(plain(v), k)));
  if (!isNew) {
    const notPassed = reviews
      .filter((v) => plain(v) === null || v.verdict !== "pass")
      .map((v) => (plain(v) ? `${String(v.name ?? "?")}${v.why ? ` (${String(v.why).slice(0, 200)})` : ""}` : "?"));
    return notPassed.length > 0
      ? refuse(`reviewer(s) did not pass: ${notPassed.join(", ")}`)
      : refuse("legacy pass-only record is refused: it carries no review evidence (findings, triage or reviewRound)");
  }
  if (r.triageSchema !== 1) return refuse("triageSchema is not 1");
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
  const failing: Array<{ reviewer: string; findings: string[] }> = [];
  for (const v of reviews) {
    if (v.failed !== false) return refuse(`${v.name}: failed must be false`);
    if (v.invalidDeferral !== false) return refuse(`${v.name}: invalidDeferral must be false`);
    if (v.verdict !== "pass" && v.verdict !== "fail") return refuse(`${v.name}: verdict is ${JSON.stringify(v.verdict)}`);
    if (!Array.isArray(v.findings) || !v.findings.every((f: unknown) => typeof f === "string")) return refuse(`${v.name}: findings is not an array of strings`);
    if (v.findingCount !== v.findings.length) return refuse(`${v.name}: findingCount ${JSON.stringify(v.findingCount)} does not match ${v.findings.length} findings`);
    const trimmed = v.findings.map((f: string) => f.trim());
    if (trimmed.some((f: string) => f === "")) return refuse(`${v.name}: a finding is blank`);
    if (new Set(trimmed).size !== trimmed.length) return refuse(`${v.name}: a finding repeats`);
    if (v.verdict === "pass" && v.findings.length > 0) return refuse(`${v.name}: a pass carries findings`);
    if (v.verdict === "fail" && v.findings.length === 0) return refuse(`${v.name}: a fail has no findings`);
    if (v.verdict === "fail") failing.push({ reviewer: v.name, findings: v.findings });
  }
  const triage = plain(r.triage);
  if (failing.length === 0) {
    if (r.triage === undefined || r.triage === null) return accept("all reviewers passed");
    if (!triage || !Array.isArray(triage.dispositions)) return refuse("triage is not a dispositions record");
    return triage.dispositions.length === 0 ? accept("all reviewers passed") : refuse("triage has dispositions but no review failed");
  }
  if (!triage) return refuse("a review failed and the record has no triage");
  if (triage.round !== round) return refuse(`triage is for round ${JSON.stringify(triage.round)}, not the record's round ${round}`);
  if (typeof triage.head !== "string" || !HEX40.test(triage.head) || triage.head.toLowerCase() !== r.head.toLowerCase()) {
    return refuse("triage is for another head");
  }
  if (!Array.isArray(triage.dispositions)) return refuse("triage has no dispositions array");
  const slug = slugify(r.name);
  const expected = new Map<string, { reviewer: string; finding: string }>();
  for (const f of failing) {
    f.findings.forEach((finding, i) => expected.set(findingRef(slug, r.head, round, f.reviewer, i + 1), { reviewer: f.reviewer, finding }));
  }
  for (const d of triage.dispositions) {
    const p = plain(d);
    if (!p) return refuse("a disposition is not an object");
    const want = expected.get(p.ref);
    if (!want) return refuse(`disposition ref ${JSON.stringify(p.ref)} is not a finding under review`);
    if (p.reviewer !== want.reviewer || p.finding !== want.finding) return refuse(`disposition ${p.ref} does not match its original reviewer and finding`);
  }
  const refs = [...expected.keys()];
  const res = resolveDispositions(refs, triage.dispositions, "repair");
  if (!res.clear) {
    const fixed = triage.dispositions.filter((d: any) => plain(d)?.outcome === "fixed").map((d: any) => `${d.ref}: fixed, not a decline`);
    const problems = res.invalid.map((i) => `${i.ref}: ${i.problem}`).concat(res.unresolved.map((u) => `${u}: unresolved`), fixed);
    return refuse(`triage does not clear ${refs.length} finding(s): ${problems.join("; ")}`);
  }
  // resolveDispositions rules out fixed and unresolved answers here. A builder cannot turn
  // a decline into a follow-up to avoid an independent decision about scope.
  const problem = confirmationProblem(r, triage.dispositions, evidence, bar);
  if (problem) return { ok: false, reason: problem, jobEvidenceIssue: true };
  return accept(`${refs.length} finding(s) cleared: ${res.counts.declined} declined, ${res.counts.followUp} follow-up`);
}

// Structural checks on origins. Get each origin from resolveJobOrigin, or an equivalent host projection. The caller must also check the
// result digest against the submitted output before calling.
export function validateOrigins(target: unknown, builder: unknown, judges: unknown, bar: unknown): { ok: boolean; reason: string } {
  const t = plain(target);
  if (!t || !nonblank(t.run) || !nonblank(t.workflow)) return refuse("missing workflow identity");
  if (!Number.isSafeInteger(t.round) || t.round < 1) return refuse("invalid review round");
  for (const k of ORIGIN_HEX) if (typeof t[k] !== "string" || !HEX40.test(t[k])) return refuse(`invalid target ${k}`);
  if (bar !== "shared" && bar !== "personal") return refuse("unknown review bar");
  if (!Array.isArray(judges) || !judges.length) return refuse("no judge origin");
  const seen = new Set<string>();
  const families = new Set<string>();
  const byModel = new Map<string, string>();
  for (const [i, raw] of [builder, ...judges].entries()) {
    const o = plain(raw);
    const who = i === 0 ? "builder" : `judge ${i}`;
    if (!o) return refuse(`${who} origin is not an object`);
    for (const k of ORIGIN_TEXT) {
      if (!nonblank(o[k]) || o[k] !== o[k].trim()) return refuse(`${who} origin has invalid ${k}`);
    }
    if (typeof o.output_sha256 !== "string" || !HEX64.test(o.output_sha256)) return refuse(`${who} has no output digest`);
    if (o.run !== t.run || o.workflow !== t.workflow || o.round !== t.round) return refuse(`${who} origin is for another run or round`);
    for (const k of ORIGIN_HEX) {
      if (typeof o[k] !== "string" || o[k].toLowerCase() !== t[k].toLowerCase()) return refuse(`${who} origin is for another ${k}`);
    }
    // runId, threadId and stage must each be distinct. providerInstanceId is required but may repeat: one provider can serve many threads.
    for (const k of ["runId", "threadId", "stage"]) {
      const key = k + ":" + o[k];
      if (seen.has(key)) return refuse(`${who} repeats a ${k}`);
      seen.add(key);
    }
    if (o.blind !== (i !== 0)) return refuse(`${who} has the wrong blind review role`);
    const model = o.executedModel.toLowerCase();
    const family = o.family.toLowerCase();
    if (byModel.has(model) && byModel.get(model) !== family) return refuse("conflicting model families");
    byModel.set(model, family);
    if (i !== 0) families.add(family);
  }
  if (bar === "shared" && families.size < 2) return refuse("shared review needs two model families");
  return accept("independent review origins");
}

// Read the agent step from workflow show and the job from a separate t3_thread_read.
// The host supplies the assignment, its Git target, model mapping and digest function.
// A match proves where the result came from. validateOrigins still checks independence.
export function resolveJobOrigin(input: unknown, sha256: (text: string) => string): {
  ok: boolean; reason: string; origin?: Record<string, unknown>;
} {
  return matchJobOrigin(input, sha256, false);
}

function matchJobOrigin(input: unknown, sha256: (text: string) => string, triage: boolean): {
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
  if (!exactText(a.stage) || !["builder", "judge"].includes(a.role) || typeof a.blind !== "boolean") {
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
  if (triage) {
    // The proposal and fresh confirmation jobs follow the pinned commit.
    // Their exact stage names and returned answers are checked by readTriageEvidence.
    if (adopt || !(time(pin.endedAt) <= start) || !plain(result)) return refuse("stale or missing triage decision");
  } else if (a.role === "judge") {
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
  } else {
    const built = a.fixRounds === 0 ? /^implement(?:-slice-.+)?$/.test(a.stage)
      : a.stage === "fix-gaps" + suffix || a.stage === "fix-review" + suffix;
    const proposal = a.stage === "assess-review-r" + target.round || a.stage === "fix-review-f" + (a.fixRounds + 1);
    if (adopt || a.blind || !(built && end <= time(pin.startedAt) || proposal && time(pin.endedAt) <= start)
        || (!nonblank(result) && !Array.isArray(plain(result)?.dispositions))) return refuse("wrong builder stage or missing result");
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
  if (r.triage !== undefined && r.triage !== null) return refuse("the record carries triage: not a clean review");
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

// Only the current proposal goes to each new thread. A vote binds the exact
// target and every proposed answer, including private reasons and scope.
export function triagePacket(r: any): string {
  return JSON.stringify({
    run: r.name, workflow: r.workflowId, head: r.head, tree: r.tree, base: r.baseSha,
    round: r.reviewRound, fixRounds: r.reviewFixRounds, proposal: r.triage.proposal,
    dispositions: r.triage.dispositions.map((d: any) => ({
      ref: d.ref, reviewer: d.reviewer, finding: d.finding, outcome: d.outcome,
      test: d.test, section: d.section, scope: d.scope, reason: d.reason, check: d.check,
    })),
  });
}

// Neither a submitted record nor its author supplies the answers or the jobs.
// Return no evidence on any incomplete read. acceptReviews then reports the
// underlying malformed record or the unconfirmed proposal.
export function readTriageEvidence(
  r: any, phase: "write" | "completed", read: (workflow: string, stages: string[]) => Promise<any>,
  sha256: (text: string) => string,
): Promise<unknown> {
  return (async () => {
    // Without evidence, only a structurally valid triage reaches confirmation.
    // Leave malformed records and clean votes to the caller's normal validation.
    if (!acceptReviews(r).jobEvidenceIssue) return undefined;
    if (!r?.triage || !exactText(r.workflowId) || !Array.isArray(r.triage.dispositions)
        || !Array.isArray(r.expectedReviewers) || !r.expectedReviewers.every(exactText)) return { readFailure: "malformed triage assignment" };
    const proposal = r.triage.proposal;
    const assessment = "assess-review-r" + r.reviewRound;
    if (proposal !== assessment && !(Number.isSafeInteger(r.fixRounds) && r.fixRounds > r.reviewFixRounds
        && proposal === "fix-review-f" + r.fixRounds)) return { readFailure: "unexpected proposal stage" };
    const judges = r.expectedReviewers.slice(0, 2);
    const stages = [proposal, ...judges.map((name: string) => "confirm-r" + r.reviewRound + "-" + name)];
    const data = await read(r.workflowId, stages);
    if (!data?.ok) return { readFailure: data?.reason || "execution-failure: review job read failed" };
    const { journal, reads } = data;
    const { run, reviewers, steps } = journal;
    if (run.runId !== r.workflowId || run.workflow !== "change" || reads.length !== stages.length
        || !Array.isArray(reviewers) || JSON.stringify(reviewers.map((v: any) => v.name)) !== JSON.stringify(r.expectedReviewers)) return { readFailure: "workflow or reviewer roster mismatch" };
    if (phase === "write" ? run.status !== "running" || run.result != null
        : run.status !== "completed" || run.result?.outcome !== "completed" || run.result?.name !== r.name) return { readFailure: "wrong workflow state for confirmation" };
    const target = { run: r.name, workflow: r.workflowId, head: r.head, tree: r.tree, base: r.baseSha, round: r.reviewRound };
    const packet = triagePacket(r);
    const pins = steps.filter((s: any) => s.name === "pin-triage-r" + r.reviewRound);
    if (pins.length !== 1 || pins[0].kind !== "step" || pins[0].status !== "completed" || pins[0].result !== packet) return { readFailure: "missing or stale proposal pin" };
    const digest = sha256(packet);
    const origins = [];
    const confirmations = [];
    const answers = r.triage.dispositions;
    for (const [i, stage] of stages.entries()) {
      const step = steps.find((s: any) => s.name === stage);
      const threadRead = reads.find((v: any) => v.stage === stage)?.threadRead;
      if (!step?.result || !threadRead) return { readFailure: "missing proposal or confirmation job" };
      if (i ? !(Date.parse(pins[0].endedAt) <= Date.parse(step.startedAt))
          : !(Date.parse(step.endedAt) <= Date.parse(pins[0].startedAt))) return { readFailure: "job order does not match the proposal pin" };
      const assignment = { ...target, stage, attempt: step.attempts, fixRounds: r.reviewFixRounds,
        output_sha256: sha256(JSON.stringify(step.result)), role: i ? "judge" : "builder", blind: i > 0 };
      if (i > 0 && (threadRead.thread?.runCount !== 1 || threadRead.recentRuns?.length !== 1)) return { readFailure: "confirmation thread was reused" };
      const familyByModel = data.familyByModel;
      const match = matchJobOrigin({ target, assignment, journal, threadRead, familyByModel }, sha256, true);
      if (!match.ok || !match.origin) return { readFailure: match.reason };
      origins.push(match.origin);
      const result = step.result;
      if (i === 0) {
        if (!Array.isArray(result.dispositions) || result.dispositions.length !== answers.length) return { readFailure: "proposal count differs from recorded answers" };
        for (const d of answers) {
          const original = result.dispositions.find((v: any) => v.ref === d.ref);
          if (!original || ANSWER_KEYS.some((key) => original[key] !== d[key])) return { readFailure: "the proposed disposition changed" };
        }
        continue;
      }
      if (match.origin.providerInstanceId !== reviewers[i - 1].instanceId || result.digest !== digest
          || !Array.isArray(result.answers) || result.answers.length !== answers.length) return { readFailure: "confirmation instance, digest or answer count differs" };
      for (const d of answers) {
        const response = result.answers.find((v: any) => v.ref === d.ref);
        if (!response || !nonblank(response.reason)) return { readFailure: "missing confirmation or blank reason" };
        confirmations.push({ ...d, judge: match.origin.runId, confirms: response.verdict === "confirm" });
      }
    }
    return { target, builder: origins[0], judges: origins.slice(1), confirmations };
  })().catch(() => ({ readFailure: "execution-failure: could not resolve the review jobs" }));
}

function confirmationProblem(r: any, proposals: any[], evidence: unknown, bar: unknown): string | null {
  const ev = plain(evidence);
  const issue = (reason: string, proposal = proposals[0]) => `unconfirmed ${proposal.outcome}: ${reason}`;
  if (!ev) return issue("no host-resolved evidence");
  if (ev.readFailure) return ev.readFailure;
  const t = plain(ev.target);
  if (!t || t.run !== r.name || typeof t.head !== "string" || t.head.toLowerCase() !== r.head.toLowerCase() || t.round !== r.reviewRound) {
    return issue("the evidence is for another run, head or round");
  }
  const judges: any[] = Array.isArray(ev.judges) ? ev.judges.map(plain) : [];
  const roster = validateOrigins(t, ev.builder, judges, bar);
  if (!roster.ok) return issue(roster.reason);
  const wanted = new Set(proposals.map((d) => d.ref));
  const confirmations: any[] = Array.isArray(ev.confirmations) ? ev.confirmations.map(plain) : [];
  if (confirmations.some((c) => !c || !wanted.has(c.ref))) return issue("unknown confirmation reference");
  for (const d of proposals) {
    const mine = confirmations.filter((c) => c.ref === d.ref);
    if (!mine.length) return issue("missing blind-judge confirmation", d);
    if (mine.some((c) => c.confirms !== true)) return issue("withdrawn or not confirmed", d);
    // Confirm the classification and its rationale, not just the original finding.
    if (mine.some((c) => c.finding !== d.finding || ANSWER_KEYS.some((k) => c[k] !== d[k]))) {
      return issue("the finding or proposed answer changed", d);
    }
    // Each confirmation is keyed by its judge's actual runId. A run ID no judge carries is refused as "judge has no origin".
    const runIds = new Set(mine.map((c) => c.judge));
    if (runIds.size !== mine.length) return issue("duplicate confirmation", d);
    const named = judges.filter((j) => runIds.has(j.runId));
    if (named.length !== runIds.size) return issue("judge has no origin", d);
    const quorum = validateOrigins(t, ev.builder, named, bar);
    if (!quorum.ok) return issue(quorum.reason, d);
  }
  return null;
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

function has(v: any, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(v, key);
}

function refOf(reply: unknown): string {
  const p = plain(reply);
  return p && typeof p.ref === "string" ? p.ref : "";
}

// The first problem with one answer in this mode, or null when the answer is valid.
function answerProblem(reply: unknown, mode: string): string | null {
  const a = plain(reply);
  if (!a) return "the answer is not an object";
  for (const k of ANSWER_KEYS) if (typeof a[k] !== "string") return `${k} is missing or not a string`;
  if (!OUTCOMES.includes(a.outcome)) return `outcome ${JSON.stringify(a.outcome)} is not one of ${OUTCOMES.join(", ")}`;
  if (a.outcome === "fixed") {
    if (mode !== "repair") return "fixed is not allowed in assess mode";
    if (!nonblank(a.check)) return "fixed needs the check that proves the fix";
    return a.test === "" ? null : "fixed leaves test empty";
  }
  if (a.outcome === "unresolved") {
    if (!nonblank(a.reason)) return "unresolved needs the real fix it requires";
    return a.test === "" ? null : "unresolved leaves test empty";
  }
  if (a.outcome === "declined") {
    if (!DECLINE_TESTS.includes(a.test)) return "declined needs the failed test: real, useful or maintainable";
    if (!nonblank(a.reason)) return "declined needs a reason with its evidence";
    if (a.test === "maintainable" && !nonblank(a.section)) return "a maintainability decline needs a design-principles section";
    return null;
  }
  if (a.test !== "in-intent") return "a follow-up needs test in-intent";
  if (!nonblank(a.scope)) return "a follow-up needs a scope: why it is unrelated and existed before this change";
  if (!nonblank(a.reason)) return "a follow-up needs a reason";
  return null;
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
