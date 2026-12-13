// The one rule for whether a change record's review evidence is trusted. Pure: no imports and only `export function`, so the T3 loader and
// tests/t3-workflows/ts_loader.js both load it as it is. merge-gate.ts calls acceptReviews before it accepts a record.
// Only ordinary diff reviews write the new evidence (findings, findingCount, failed, invalidDeferral, triage). A record without it is judged by the
// old pass-only rule, so older records keep their meaning.

const OUTCOMES = ["fixed", "declined", "follow-up", "unresolved"];
const DECLINE_TESTS = ["real", "useful", "maintainable"];
const ANSWER_KEYS = ["ref", "outcome", "test", "section", "scope", "reason", "check"];
const NEW_RECORD_KEYS = ["reviewRound", "triageSchema", "expectedReviewers", "triage", "triageHistory"];
const NEW_REVIEW_KEYS = ["findings", "findingCount", "failed", "invalidDeferral"];
const HEX40 = /^[0-9a-f]{40}$/i;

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
 * Accept or refuse a change record's review evidence. A record with none of the new fields is the old pass-only record: accepted only when every
 * reviewer passed. A new record must name its run, head, round and full roster; every vote must be explicit and unblocked with its original findings
 * and count; an all-pass record carries no current triage; a record with a failed vote needs a triage whose references match the independent findings
 * exactly and clear by declines or follow-ups.
 */
export function acceptReviews(rec: unknown): { ok: boolean; reason: string } {
  const r = plain(rec);
  if (!r) return refuse("change record is not an object");
  if (!Array.isArray(r.reviews) || r.reviews.length === 0) return refuse("change record holds no reviews");
  const reviews: any[] = r.reviews;
  const isNew = NEW_RECORD_KEYS.some((k) => has(r, k)) || reviews.some((v) => plain(v) !== null && NEW_REVIEW_KEYS.some((k) => has(plain(v), k)));
  if (!isNew) {
    const notPassed = reviews
      .filter((v) => plain(v) === null || v.verdict !== "pass")
      .map((v) => (plain(v) ? `${String(v.name ?? "?")}${v.why ? ` (${String(v.why).slice(0, 200)})` : ""}` : "?"));
    return notPassed.length > 0 ? refuse(`reviewer(s) did not pass: ${notPassed.join(", ")}`) : accept("legacy pass-only record");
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
  return accept(`${refs.length} finding(s) cleared: ${res.counts.declined} declined, ${res.counts.followUp} follow-up`);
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
