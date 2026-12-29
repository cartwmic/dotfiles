// The pure checks in change/intent.ts: the examples an intent carries, the closeout form, and what a closeout refuses.
import assert from "node:assert/strict";
import { test } from "node:test";
import { authorize, checkAsk, checkCloseout, closeoutTemplate, hashIntent, intentBody, planeLine, question, reservedQuestion } from "../../dot_local/share/agent-harness/change/intent.ts";
import { overrideTarget } from "../../dot_local/share/agent-harness/change/override.ts";
import type { Card, Closeout, Intent, RecordFile } from "../../dot_local/share/agent-harness/change/intent.ts";

const EXAMPLES = ["You can ask for a refund by text.", "You see the refund date."];
const INTENT: Intent = {
  repo: "cartwmic/scratch", source: "owner-1", lines: ["1. Refunds by text."], exclusions: [],
  plane: "Plane: AGENT-1", design: "design: skipped small change", exceptions: [], examples: EXAMPLES,
};
const RECORD: RecordFile = { ...INTENT, sha256: hashIntent(INTENT), card: "" };
const TESTS = ["test_refund.py::test_text", "test_refund.py::test_date"];
const onMain = (path: string) => { if (path !== "test_refund.py") throw Error("not on main: " + path); return "def test_text(): pass\ndef test_date_old(): pass\n# test_date, test a (b), test_café\n"; };

function filled(): Closeout {
  const out = closeoutTemplate(RECORD);
  out.asked = [{ words: "let me text for a refund", proof: "Sent a text, got the refund", not_done: "" }];
  out.lines[0].proof = "Sent a text, got the refund";
  out.examples.forEach((row, i) => Object.assign(row, { test: TESTS[i], proof: "Read the reply" }));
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
  assert.match(spendAsk.decision, /^Approve spend for cartwmic\/scratch#7 \(commit aaaaaaaa, intent [0-9a-f]{8}\)\?$/);
  assert.equal(spendAsk.decision.includes(head), false);
  assert.equal(spendAsk.decision.includes(spendRec.sha256), false);
  assert.match(spendAsk.recommendation, /^Check spend on cartwmic\/scratch#7 before approving;/);
  assert.match(reservedQuestion(withExceptions(["one-way-door"]), 7, head)!.decision, /^Approve one-way-door for /);
  assert.match(reservedQuestion(withExceptions(["protected-paths", "spend"]), 7, head)!.decision, /^Approve spend for /);
});

test("a request to the owner needs a recommendation and a first sentence of at most 120 characters", () => {
  const ask = (recommendation: unknown, line = "1. Refunds by text.") => () => checkAsk({ ...INTENT, background: "2026-01-01 A large list delayed 3 searches. No fix proved.", recommendation, lines: [line, "2. " + "y".repeat(300)] } as Intent);
  for (const missing of [undefined, null, "", "  ", "two\nlines", 7]) assert.throws(ask(missing), /^Error: Add a recommendation: one plain sentence/, String(missing));
  const sentence = (length: number) => "1. " + "x".repeat(length - 1) + ". " + "Then more. ".repeat(30);
  ask(" Yes. ", sentence(120))();
  assert.throws(ask("Yes.", sentence(121)), /The first sentence of line 1 is 121 characters and the limit is 120\./);
});

test("the form repeats the intent and leaves every answer empty", () => {
  const blank = { proof: "", not_done: "" };
  assert.deepEqual(closeoutTemplate(RECORD), {
    intent: RECORD.sha256, asked: [{ words: "", ...blank }], lines: [{ line: "1. Refunds by text.", ...blank }],
    examples: EXAMPLES.map(example => ({ example, test: "", ...blank })), friction: "",
  });
  const { examples: _, ...before } = RECORD;
  assert.deepEqual(closeoutTemplate(before).examples, []);
});

test("a full closeout reports every row", () => {
  const out = filled();
  assert.deepEqual(checkCloseout(RECORD, out, onMain), { notDone: 0, notRun: 2, report: [
    "Done: let me text for a refund\n  Sent a text, got the refund",
    "Done: 1. Refunds by text.\n  Sent a text, got the refund",
    ...EXAMPLES.map((example, i) => "Done: " + example + "\n  Read the reply\n  Test named, not run: " + TESTS[i] + "\n  Found at line " + ["1: def test_text(): pass", "3: # test_date, test a (b), test_café"][i]),
  ] });
});

test("a row not done needs a reason and no test", () => {
  const out = filled();
  Object.assign(out.lines[0], { proof: "", not_done: "Moved to AGENT-2" });
  Object.assign(out.examples[1], { proof: "", not_done: "Moved to AGENT-2", test: "" });
  const { notDone, notRun, report } = checkCloseout(RECORD, out, onMain);
  assert.deepEqual([notDone, notRun], [2, 1]);
  assert.equal(report[1], "NOT DONE: 1. Refunds by text.\n  Moved to AGENT-2");
});

const GAPS: [string, (out: Closeout) => unknown][] = [
  ["the owner's words", out => { out.asked[0].words = ""; }],
  ["into asked", out => { out.asked = []; }],
  ["exactly one of proof", out => { out.lines[0].proof = ""; }],
  ["words: the owner's words", out => { out.asked.push({ proof: "It came", not_done: "" } as Closeout["asked"][0]); }],
  ["Add the field not_done", out => { out.asked.push({ words: "and deliver it", proof: "It came" } as Closeout["asked"][0]); }],
  ["Add the field proof", out => { out.asked.push({ words: "and deliver it", not_done: "Moved to AGENT-2" } as Closeout["asked"][0]); }],
  ["Add the field line to row 1 of lines", out => { delete (out.lines[0] as Partial<Closeout["lines"][0]>).line; }],
  ["Add the field example to row 2 of examples", out => { delete (out.examples[1] as Partial<Closeout["examples"][0]>).example; }],
  ["Add the field examples", out => { delete (out as Partial<Closeout>).examples; }],
  ["Add the field test", out => { delete (out.examples[0] as Partial<Closeout["examples"][0]>).test; }],
  ["exactly one of proof", out => { out.asked[0].not_done = "also not done"; }],
  ["one line of proof", out => { out.lines[0].proof = "two\nlines"; }],
  ["lines must repeat", out => { out.lines = []; }],
  ["lines must repeat", out => { out.lines[0].line = "1. Refunds."; }],
  ["examples must repeat", out => out.examples.pop()],
  ["examples must repeat", out => out.examples.reverse()],
  ["path::name", out => { out.examples[0].test = ""; }],
  ["path::name", out => { out.examples[0].test = "test_refund.py"; }],
  ["path::name", out => { out.examples[0].test = "test_refund.py::Dates::test_date"; }],
  ["test_refund.py::test_gone: that name is not in the file on origin/main. Correct the name", out => { out.examples[0].test = "test_refund.py::test_gone"; }],
  ["test_refund.py::test_date_ol: that name is not in the file", out => { out.examples[0].test = "test_refund.py::test_date_ol"; }],
  ["test_refund.py::test . (b): that name is not in the file", out => { out.examples[0].test = "test_refund.py::test . (b)"; }],
  ["test_refund.py::test_caf: that name is not in the file", out => { out.examples[0].test = "test_refund.py::test_caf"; }],
  ["Name the test as path::name", out => { out.examples[0].test = "test_refund.py:: "; }],
  ["test_gone.py::test_text: not on main: test_gone.py", out => { out.examples[0].test = "test_gone.py::test_text"; }],
  ["friction", out => { out.friction = " "; }],
  ["another intent", out => { out.intent = "0".repeat(64); }],
];
test("a closeout with a gap is refused", () => {
  for (const [message, spoil] of GAPS) {
    const out = filled();
    spoil(out);
    assert.throws(() => checkCloseout(RECORD, out, onMain), (err: Error) => err.message.includes(message), message);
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
