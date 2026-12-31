// The pure checks in change/intent.ts: the examples an intent carries, the closeout form, and what a closeout refuses.
import assert from "node:assert/strict";
import { test } from "node:test";
import { authorize, checkAsk, checkCloseout, closeoutTemplate, hashIntent, intentBody, planeLine, question, reservedQuestion } from "../../dot_local/share/agent-harness/change/intent.ts";
import { overrideTarget } from "../../dot_local/share/agent-harness/change/override.ts";
import { addMark, addReview, answerProblem, fitsQuestion, markQuestion, needsWrongCheck, newRound, openReasons, ownerQuestionProblem } from "../../dot_local/share/agent-harness/change/review.ts";
import type { Card, Closeout, Intent, RecordFile } from "../../dot_local/share/agent-harness/change/intent.ts";

const EXAMPLES = ["You can ask for a refund by text.", "You see the refund date."];
const INTENT: Intent = {
  repo: "cartwmic/scratch", source: "owner-1", lines: ["1. Refunds by text."], exclusions: [],
  plane: "Plane: AGENT-1", design: "design: skipped small change", exceptions: [], examples: EXAMPLES,
};
const RECORD: RecordFile = { ...INTENT, sha256: hashIntent(INTENT), card: "" };
const version = "1".repeat(40);

function filled(): Closeout {
  const out = closeoutTemplate(RECORD);
  out.asked[0].words = "let me text for a refund";
  out.observations.saved = { kind: "use", version, action: "Reopened the saved date", result: "Friday was selected" };
  for (const row of [...out.asked, ...out.lines, ...out.examples]) row.evidence = ["saved"];
  for (const row of out.examples) row.test = { command: "test_date", version, result: "Passed" };
  out.friction = "none";
  return out;
}

test("examples are plain one-line sentences and change the hash", () => {
  for (const examples of [[], [""], ["two\nlines"], "one string"]) {
    assert.throws(() => hashIntent({ ...INTENT, examples } as Intent), /example/, JSON.stringify(examples));
  }
  const { examples: _, ...before } = INTENT;
  assert.notEqual(hashIntent(before), hashIntent(INTENT));
});

test("a small repair needs a reason and what was repaired, one line each, and allows no exception", () => {
  const said = { reason: "It repairs one of our own tests.", repaired: "The price test no longer fails at midnight." };
  const small = { ...INTENT, small: said };
  const hashes = [INTENT, small, { ...small, small: { ...said, reason: "Another reason." } }, { ...small, small: { ...said, repaired: "Another repair." } }].map(hashIntent);
  assert.equal(new Set(hashes).size, 4);
  for (const empty of [undefined, "", " ", "two\nlines", true]) for (const name of ["reason", "repaired"]) {
    assert.throws(() => hashIntent({ ...INTENT, small: { ...said, [name]: empty } } as unknown as Intent), new RegExp("one line in small\\." + name));
  }
  for (const other of [null, "a reason", {}]) assert.throws(() => hashIntent({ ...INTENT, small: other } as unknown as Intent), /one line in small\.reason/);
  assert.throws(() => hashIntent({ ...small, exceptions: ["work-machine"] }), /exceptions is not small/);
});

test("one reviewer who objects is enough for a question about a small repair, and two about approved work", () => {
  const objects = (record: any, name: string) => addReview(record, 1, { name, model: "m", executedModel: "m", kind: "full", covered: [], skipped: [], fits: false, fitsReason: "He would notice it." } as any, []);
  const none = newRound({ repo: "cartwmic/scratch", pr: 7, rounds: [], findings: [], marks: {} } as any, { head: "a".repeat(40), fork: "b".repeat(40), intent: "c".repeat(64), run: "r" } as any);
  const one = objects(none, "first"), two = objects(one, "second");
  assert.equal(fitsQuestion(none, true), undefined);
  assert.match(fitsQuestion(one, true)!.decision, /^Merge this repair although a reviewer objects\? You were not asked before/);
  assert.equal(fitsQuestion(one), undefined);
  assert.match(fitsQuestion(two)!.decision, /^Merge this change although a reviewer says it does not fit what you approved\?/);
  assert.deepEqual(fitsQuestion(two)!.choices.map((c: any) => c.value), ["approve", "reject"]);
  assert.ok(fitsQuestion(two)!.choices.every((c: any) => typeof c.description === "string" && c.description.length > 10));
});

test("ownerQuestionProblem and markQuestion enforce plain-English question, you-voice, and choice descriptions", () => {
  const story = { what: "Plane sync keeps your priorities.", happened: "2026-12-30 Review found a gap.", today: "Older priorities are not covered." };
  assert.match(ownerQuestionProblem("", "Merge now", "Hold it", story)!, /missing --question/);
  assert.match(ownerQuestionProblem("Accept cut in cartwmic/dotfiles#3395?", "Merge now", "Hold it", story)!, /repository name or PR number/);
  assert.match(ownerQuestionProblem("Accept cut for the owner?", "Merge now", "Hold it", story)!, /address the owner as 'you'/);
  assert.match(ownerQuestionProblem("Start protection from your next change?", "", "Hold it", story)!, /missing --approve/);
  assert.match(ownerQuestionProblem("Start protection from your next change?", "Merge now", "", story)!, /missing --reject/);
  assert.match(ownerQuestionProblem("Start protection from your next change?", "TBD", "Hold it", story)!, /missing --approve/);
  assert.match(ownerQuestionProblem("Start protection from your next change?", "Merge now", "see above", story)!, /missing --reject/);
  assert.match(ownerQuestionProblem("Start protection from your next change?", "Merge now", "Hold it", { ...story, what: "The owner uses Plane." })!, /story\.what/);
  assert.equal(ownerQuestionProblem("Keep the on/off switch and yes/no choice for now?", "Merge now; protection starts on your next change", "Hold the merge until older priorities are protected", story), null);

  const rec = newRound({ repo: "cartwmic/dotfiles", pr: 3395, rounds: [], findings: [], marks: {} } as any, { head: "a".repeat(40), fork: "b".repeat(40), intent: "c".repeat(64), run: "r" } as any);
  const withFinding = addReview(rec, 1, { name: "astra", model: "m", executedModel: "m", kind: "full", covered: [], skipped: [], fits: true, fitsReason: "" } as any,
    [{ key: "line-1", where: "sync.py", breaks: "Older priorities are not protected.", serious: true }]);
  const ask = markQuestion(withFinding, "1-astra-1", {
    mark: "follow-up", reason: "No history before account split.", at: "2026-12-30T19:00:00Z",
    cut: { impact: "small", loss: "Old priorities", recommendation: "Approve: starts with your next change.", list: "AGENT-840", comment: "c1" },
    question: "Can priority protection start from your next change?",
    approveText: "Merge now; protection starts with your next change",
    rejectText: "Hold the merge until older priorities are also protected",
  });
  assert.equal(ask.decision, "Can priority protection start from your next change?");
  assert.equal(ask.decision.includes("cartwmic/dotfiles"), false);
  assert.equal(ask.decision.includes("#3395"), false);
  assert.deepEqual(ask.choices, [
    { value: "approve", description: "Merge now; protection starts with your next change" },
    { value: "reject", description: "Hold the merge until older priorities are also protected" },
  ]);
  // Legacy fallback without lead-written question still avoids repo#pr and double periods
  const fallback = markQuestion(withFinding, "1-astra-1", {
    mark: "follow-up", reason: "No history.", at: "2026-12-30T19:00:00Z",
    cut: { impact: "small", loss: "Old priorities.", recommendation: "Approve.", list: "AGENT-840", comment: "c1" },
  });
  assert.equal(fallback.decision.includes("cartwmic/dotfiles"), false);
  assert.equal(fallback.decision.includes(".."), false);
  assert.ok(fallback.choices.every((c: any) => typeof c.description === "string" && c.description.length > 10));
});

test("a Plane item is its key, its line or its link, and anything else is left for a person to say", () => {
  for (const given of ["Plane: AGENT-1", "AGENT-1", " agent-1 ", "plane: agent-1", "Plane:AGENT-1", "https://plane.example/personal/browse/AGENT-1", "https://plane.example/browse/AGENT-1/"]) {
    assert.equal(planeLine(given), "Plane: AGENT-1", given);
  }
  for (const given of ["", "Plane: ", "Plane: none", "AGENT-0", "AGENT", "AGENT-1, AGENT-2", "see AGENT-1", undefined]) assert.equal(planeLine(given), given);
});

test("a recommendation is on the card and changes neither the hash nor the text the owner approves", () => {
  const asked = { ...INTENT, recommendation: "Yes: one revert undoes it." };
  const background = "2026-01-01 A large list delayed 3 searches. No fix proved.";
  assert.deepEqual(question({ ...asked, background }), { ...question(asked), background });
  assert.equal(hashIntent({ ...asked, background }), hashIntent(INTENT));
  assert.equal(hashIntent(asked), hashIntent(INTENT));
  assert.deepEqual(question(asked), { ...question(INTENT), recommendation: "Yes: one revert undoes it." });
});

test("question uses readable plain text with full terms and authorize accepts both plain and legacy JSON cards", () => {
  const full: Intent = {
    ...INTENT,
    lines: ["1. Refunds by text.", "2. Confirmation arrives within one minute."],
    exclusions: ["No auto-refunds", "No foreign cards"],
    exceptions: ["spend"],
    recommendation: "Yes: one revert undoes it.",
  };
  const record: RecordFile = { ...full, sha256: hashIntent(full), card: "c-1" };
  const ask = question(record);
  assert.equal(ask.decision.includes("{"), false);
  assert.equal(ask.decision.includes(record.sha256), false);
  assert.match(ask.decision, /^1\. Refunds by text\.\n2\. Confirmation arrives within one minute\./);
  assert.match(ask.decision, /Not included:\n- No auto-refunds\n- No foreign cards/);
  assert.match(ask.decision, /Examples:\n- You can ask for a refund by text\.\n- You see the refund date\./);
  assert.match(ask.decision, /Needs your yes for: spend/);
  assert.match(ask.decision, /Repository: cartwmic\/scratch \(Plane: AGENT-1\)\./);
  assert.deepEqual(ask.intent, JSON.parse(intentBody(record)));

  const baseCard: Card = {
    id: "c-1", key: ask.key, decision: ask.decision,
    choices: ["approve", "reject"], choice: "approve", answeredBy: "owner",
  };
  authorize(record, baseCard);
  authorize(record, { ...baseCard, decision: "Approve this intent? " + intentBody(record) });
  assert.throws(() => authorize(record, { ...baseCard, decision: "1. Different intent." }), /does not contain the approved intent/);
});

test("reservedQuestion skips work-machine and protected-paths while keeping spend and one-way-door", () => {
  const withExceptions = (exceptions: string[]): RecordFile => {
    const intent = { ...INTENT, exceptions };
    return { ...intent, sha256: hashIntent(intent), card: "c1" };
  };
  const head = "a".repeat(40);
  assert.equal(reservedQuestion(withExceptions([]), 7, head), undefined);
  assert.equal(reservedQuestion(withExceptions(["work-machine"]), 7, head), undefined);
  assert.equal(reservedQuestion(withExceptions(["protected-paths"]), 7, head), undefined);
  assert.equal(reservedQuestion(withExceptions(["work-machine", "protected-paths"]), 7, head), undefined);
  const spendRec = withExceptions(["spend"]);
  const spendAsk = reservedQuestion(spendRec, 7, head)!;
  assert.equal(spendAsk.decision, "Allow spend for this change?");
  assert.equal(spendAsk.decision.includes(head), false);
  assert.equal(spendAsk.decision.includes(spendRec.sha256), false);
  assert.equal(spendAsk.decision.includes("cartwmic/scratch"), false);
  assert.match(spendAsk.recommendation, /^Check spend before approving;/);
  assert.equal(reservedQuestion(withExceptions(["one-way-door"]), 7, head)!.decision, "Allow one-way-door for this change?");
  assert.equal(reservedQuestion(withExceptions(["protected-paths", "spend"]), 7, head)!.decision, "Allow spend for this change?");
  assert.deepEqual(spendAsk.choices, [
    { value: "approve", description: "Allow spend and continue" },
    { value: "reject", description: "Block spend and hold this change" },
  ]);
});

test("a request to the owner needs a recommendation and a first sentence of at most 120 characters", () => {
  const story = {
    what: "Text refunds let the owner request a refund by SMS.",
    happened: "2026-01-01 A large list delayed 3 searches.",
    his_words: "he has not said anything on this, looked in Main chat and Plane",
    today: "No fix proved yet.",
  };
  const ask = (recommendation: unknown, line = "1. Refunds by text.") => () => checkAsk({ ...INTENT, ...story, recommendation, lines: [line, "2. " + "y".repeat(300)] } as Intent);
  for (const missing of [undefined, null, "", "  ", "two\nlines", 7]) assert.throws(ask(missing), /^Error: Add a recommendation: one plain sentence/, String(missing));
  const sentence = (length: number) => "1. " + "x".repeat(length - 1) + ". " + "Then more. ".repeat(30);
  ask(" Yes. ", sentence(120))();
  assert.throws(ask("Yes.", sentence(121)), /The first sentence of line 1 is 121 characters and the limit is 120\./);
  // Date-only, dated-TBD, bare link, TBD beside link, bare silence without search, and literal ellipsis origin are refused
  for (const bad of [
    { ...story, happened: "2026-12-30" },
    { ...story, happened: "2026-12-30 TBD" },
    { ...story, his_words: "t3-citation://v1/env/t/m" },
    { ...story, his_words: "TBD t3-citation://v1/env/t/m" },
    { ...story, his_words: "he has not said anything on this" },
    { ...story, his_words: "Origin not found in the records, looked in ..." },
  ]) {
    assert.throws(() => checkAsk({ ...INTENT, ...bad, recommendation: "Yes." } as Intent));
  }
});

test("only the evidence seen by reviewers changes the review fingerprint", () => {
  const out = closeoutTemplate(RECORD);
  const digest = () => checkCloseout(RECORD, out, true).digest;
  assert.equal(digest(), undefined);
  out.lines[0].not_done = "Waiting on the bank";
  const first = digest();
  assert.ok(first);
  out.asked[0].words = "private note";
  assert.equal(digest(), first);
  out.lines[0].not_done = "Waiting on delivery";
  assert.notEqual(digest(), first);
});

test("a passing test stays separate from reopening a saved value in use", () => {
  const out = filled();
  const report = checkCloseout(RECORD, out);
  assert.equal(report.report.filter(line => line.includes("Friday was selected")).length, 1);
  assert.deepEqual(report.versions, [version]);
  assert.equal(report.tests, 2);
  out.lines[0].evidence = [];
  assert.throws(() => checkCloseout(RECORD, out), /evidence or not_done/);
  assert.equal(checkCloseout(RECORD, out, true).missing, 1);
  out.lines[0].not_done = "Moved to another change";
  assert.equal(checkCloseout(RECORD, out).notDone, 1);
  const { examples: _, ...before } = RECORD;
  assert.deepEqual(closeoutTemplate(before).examples, []);
});

test("a fresh reader uses the complete instructions and installation waits for an observation", () => {
  const out = filled();
  out.observations.saved.kind = "instructions";
  assert.throws(() => checkCloseout(RECORD, out), /fresh reader/);
  out.observations.saved.reader = "New reader";
  assert.throws(() => checkCloseout(RECORD, out), /complete materials/);
  out.observations.saved.materials = "Guide and quick reference";
  out.observations.live = { kind: "installation", version, action: "Reopen", result: "" };
  out.lines[0].evidence.push("live");
  assert.equal(checkCloseout(RECORD, out).pending, 1);
  out.observations.live.result = "Friday";
  assert.equal(checkCloseout(RECORD, out).pending, 0);
});

const GAPS: [string, (out: Closeout) => unknown][] = [
  ["the owner's words", out => { out.asked[0].words = ""; }],
  ["into asked", out => { out.asked = []; }],
  ["Unknown observation", out => { out.lines[0].evidence = ["toString"]; }],
  ["Unknown observation", out => { out.lines[0].evidence = ["test_date"]; }],
  ["Unreferenced", out => { out.observations.extra = out.observations.saved; }],
  ["full commit", out => { out.observations.saved.version = "main"; }],
  ["action for", out => { out.observations.saved.action = ""; }],
  ["observed result", out => { out.observations.saved.result = ""; }],
  ["never both", out => { out.asked[0].not_done = "also not done"; }],
  ["lines must repeat", out => { out.lines = []; }],
  ["lines must repeat", out => { out.lines[0].line = "1. Refunds."; }],
  ["examples must repeat", out => out.examples.pop()],
  ["examples must repeat", out => out.examples.reverse()],
  ["test command", out => { out.examples[0].test.command = ""; }],
  ["test result", out => { out.examples[0].test.result = ""; }],
  ["measured seconds", out => { out.seconds = -1; }],
  ["friction", out => { out.friction = " "; }],
  ["another intent", out => { out.intent = "0".repeat(64); }],
];
test("a closeout with a gap is refused", () => {
  for (const [message, spoil] of GAPS) {
    const out = filled();
    spoil(out);
    assert.throws(() => checkCloseout(RECORD, out), (err: Error) => err.message.includes(message), message);
  }
});

test("overrideTarget accepts plain PR question while keeping full head in key and legacy wording", () => {
  const head = "a".repeat(40);
  const base: Card = {
    id: "card-ov",
    key: "land-override:example/repo#7@" + head,
    decision: "Override review for example/repo#7?",
    choice: "override",
    choices: ["override", "hold"],
    reason: "urgent hotfix",
    answeredBy: "owner",
  };
  const plain = overrideTarget(base, "card-ov");
  assert.deepEqual({ repo: plain.repo, pr: plain.pr, head: plain.head }, { repo: "example/repo", pr: 7, head });
  const legacy = overrideTarget({ ...base, decision: "Override review for example/repo#7@" + head + "?" }, "card-ov");
  assert.equal(legacy.head, head);
  assert.throws(() => overrideTarget({ ...base, decision: "Override review for example/repo#8?" }, "card-ov"), /exact PR head/);
});

test("wrong marks on fits and multi-reviewer repeats require reviewer confirmation or an owner card", () => {
  const head = "a".repeat(40), fork = "b".repeat(40), intent = "c".repeat(64);
  const rev = (name: string, fits = true, fitsReason = "") =>
    ({ name, model: "m", executedModel: "m", kind: "full", covered: [], skipped: [], fits, fitsReason }) as any;
  let rec = newRound({ repo: "cartwmic/scratch", pr: 9, rounds: [], findings: [], marks: {}, runs: [] } as any, { head, fork, intent, run: "r1" } as any);
  rec = addReview(rec, 1, rev("astra", false, "Approved setting was removed."), [
    { key: "line-1", where: "a.ts:1", breaks: "Missing setting.", serious: true },
  ]);
  rec = addReview(rec, 1, rev("opus", true, ""), []);
  // Round 2: both astra and opus repeat 1-astra-1 (multi-reviewer repeat of an earlier finding)
  const head2 = "d".repeat(40);
  rec = newRound(rec, { head: head2, fork, intent, run: "r2" } as any);
  rec = addReview(rec, 2, rev("astra", true, ""), [
    { key: "1-astra-1", approved: true, where: "a.ts:1", breaks: "Still missing setting.", serious: true },
    { key: "line-2", where: "b.ts:2", breaks: "Single-reviewer line fault.", serious: true },
  ]);
  rec = addReview(rec, 2, rev("opus", true, ""), [
    { key: "1-astra-1", approved: true, where: "a.ts:1", breaks: "Still missing setting.", serious: true },
  ]);

  const fitsFinding = rec.findings.find(f => f.id === "1-astra-fits")!;
  const repeatAstra = rec.findings.find(f => f.id === "2-astra-1")!;
  const singleLine = rec.findings.find(f => f.id === "2-astra-2")!;

  assert.equal(needsWrongCheck(rec, fitsFinding), true);
  assert.equal(needsWrongCheck(rec, repeatAstra), true);
  assert.equal(needsWrongCheck(rec, singleLine), false);

  const bareWrong = { mark: "declined" as const, reason: "Lead says wrong.", proof: "a.ts:1", at: "2026-12-30T10:00:00Z", card: "" };
  // Single-reviewer line-* still passes with proof alone
  assert.equal(answerProblem(singleLine, bareWrong, rec), "");
  // fits and multi-reviewer repeat are blocked without reviewer confirmation or owner card
  assert.match(answerProblem(fitsFinding, bareWrong, rec), /Reviewer must check the proof/);
  assert.match(answerProblem(repeatAstra, bareWrong, rec), /Reviewer must check the proof/);
  assert.throws(() => addMark(rec, "1-astra-fits", bareWrong), /Reviewer must check the proof/);

  // Even a non-approved principle repeat raised by 2+ reviewers requires reviewer confirmation
  rec = addReview(rec, 2, rev("astra", true, ""), [
    { key: "1-astra-1", approved: false, where: "a.ts:1", breaks: "Principle repeat.", serious: true },
  ]);
  const principleRepeat = rec.findings.find(f => f.breaks === "Principle repeat.")!;
  assert.equal(needsWrongCheck(rec, principleRepeat), true);
  assert.match(answerProblem(principleRepeat, bareWrong, rec), /Reviewer must check the proof/);

  // A different reviewer or different model cannot confirm the original reviewer's objection
  const otherRev = { ...bareWrong, wrongCheck: { agreed: true, reviewer: "opus", model: "m", reason: "Looks fine.", at: "2026-12-30T10:01:00Z" } };
  assert.match(answerProblem(fitsFinding, otherRev, rec), /must be confirmed by astra/);
  assert.throws(() => addMark(rec, "1-astra-fits", otherRev), /must be confirmed by astra/);
  const otherModel = { ...bareWrong, wrongCheck: { agreed: true, reviewer: "astra", model: "other-model", reason: "Looks fine.", at: "2026-12-30T10:01:00Z" } };
  assert.match(answerProblem(fitsFinding, otherModel, rec), /other-model/);

  // Reviewer agrees -> passes with no owner card
  const agreed = { ...bareWrong, wrongCheck: { agreed: true, reviewer: "astra", reason: "Owner card allows it.", at: "2026-12-30T10:01:00Z" } };
  assert.equal(answerProblem(fitsFinding, agreed, rec), "");
  const afterAgree = addMark(rec, "1-astra-fits", agreed);
  assert.equal(afterAgree.marks["1-astra-fits"].card, "");

  // Reviewer disagrees -> addMark saves the disagreement, but answerProblem and openReasons still block until fixed, cut, or owner card
  const disagreed = { ...bareWrong, wrongCheck: { agreed: false, reviewer: "astra", reason: "Coordinator order is not owner approval.", at: "2026-12-30T10:01:00Z" } };
  assert.match(answerProblem(repeatAstra, disagreed, rec), /disagreed/);
  const savedDisagreed = addMark(rec, "2-astra-1", disagreed);
  assert.equal(savedDisagreed.marks["2-astra-1"].wrongCheck?.agreed, false);
  assert.ok(openReasons(savedDisagreed, head2, intent, [{ name: "astra", model: "m" }, { name: "opus", model: "m" }]).some(r => r.includes("2-astra-1: Reviewer astra disagreed")));
  const q = markQuestion(rec, "2-astra-1", disagreed);
  assert.match(q.decision, /reviewer astra still stands by this finding/);
  assert.match(q.decision, /Coordinator order is not owner approval/);
  assert.equal(answerProblem(repeatAstra, { ...disagreed, card: "card-123" }, rec), "");

  // openReasons blocks a record containing an unconfirmed wrong mark on a multi-reviewer repeat
  const unconfirmed = { ...rec, marks: { ...rec.marks, "2-astra-1": { ...bareWrong, round: 2 } } };
  assert.ok(openReasons(unconfirmed, head2, intent, [{ name: "astra", model: "m" }, { name: "opus", model: "m" }]).some(r => r.includes("2-astra-1: Reviewer must check")));
});
