// The pure checks in change/intent.ts: the examples an intent carries, the closeout form, what a closeout refuses, and which lines declare a test.
import assert from "node:assert/strict";
import { test } from "node:test";
import { checkCloseout, closeoutTemplate, declaresTest, hashIntent } from "../../dot_local/share/agent-harness/change/intent.ts";
import type { Closeout, Intent, RecordFile } from "../../dot_local/share/agent-harness/change/intent.ts";

const EXAMPLES = ["You can ask for a refund by text.", "You see the refund date."];
const INTENT: Intent = {
  repo: "cartwmic/scratch", source: "owner-1", lines: ["1. Refunds by text."], exclusions: [],
  plane: "Plane: AGENT-1", design: "design: skipped small change", exceptions: [], examples: EXAMPLES,
};
const RECORD: RecordFile = { ...INTENT, sha256: hashIntent(INTENT), card: "" };
const LANDED = ["test_refund.py::test_text", "test_refund.py::test_date"];
const landed = (path: string, name: string) => LANDED.includes(path + "::" + name);

function filled(): Closeout {
  const out = closeoutTemplate(RECORD);
  out.asked = [{ words: "let me text for a refund", proof: "Sent a text, got the refund", not_done: "" }];
  out.lines[0].proof = "Sent a text, got the refund";
  out.examples.forEach((row, i) => Object.assign(row, { test: LANDED[i], proof: "Read the reply" }));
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
  assert.deepEqual(checkCloseout(RECORD, out, landed), { notDone: 0, report: [
    "Done: let me text for a refund\n  Sent a text, got the refund",
    "Done: 1. Refunds by text.\n  Sent a text, got the refund",
    ...EXAMPLES.map(example => "Done: " + example + "\n  Read the reply"),
  ] });
});

test("a row not done needs a reason and no test", () => {
  const out = filled();
  Object.assign(out.lines[0], { proof: "", not_done: "Moved to AGENT-2" });
  Object.assign(out.examples[1], { proof: "", not_done: "Moved to AGENT-2", test: "" });
  const { notDone, report } = checkCloseout(RECORD, out, landed);
  assert.equal(notDone, 2);
  assert.equal(report[1], "NOT DONE: 1. Refunds by text.\n  Moved to AGENT-2");
});

const GAPS: [string, (out: Closeout) => unknown][] = [
  ["the owner's words", out => { out.asked[0].words = ""; }],
  ["into asked", out => { out.asked = []; }],
  ["exactly one of proof", out => { out.lines[0].proof = ""; }],
  ["exactly one of proof", out => { out.asked[0].not_done = "also not done"; }],
  ["one line of proof", out => { out.lines[0].proof = "two\nlines"; }],
  ["lines must repeat", out => { out.lines = []; }],
  ["lines must repeat", out => { out.lines[0].line = "1. Refunds."; }],
  ["examples must repeat", out => out.examples.pop()],
  ["examples must repeat", out => out.examples.reverse()],
  ["path::name", out => { out.examples[0].test = ""; }],
  ["path::name", out => { out.examples[0].test = "test_refund.py"; }],
  ["path::name", out => { out.examples[0].test = "test_refund.py::Dates::test_date"; }],
  ["No test test_refund.py::test_gone on origin/main", out => { out.examples[0].test = "test_refund.py::test_gone"; }],
  ["friction", out => { out.friction = " "; }],
  ["another intent", out => { out.intent = "0".repeat(64); }],
];
test("a closeout with a gap is refused", () => {
  for (const [message, spoil] of GAPS) {
    const out = filled();
    spoil(out);
    assert.throws(() => checkCloseout(RECORD, out, landed), (err: Error) => err.message.includes(message), message);
  }
});

const DECLARED: [string, string, string][] = [
  ["Python", "def test_text(): pass", "test_text"],
  ["Python, async in a class", "class Dates:\n    async def test_date(self): pass", "test_date"],
  ["Go", "func TestRefund(t *testing.T) {", "TestRefund"],
  ["Rust", "#[test]\nfn refunds_by_text() {", "refunds_by_text"],
  ["Rust, public and async", "    pub async fn refunds_by_text() {", "refunds_by_text"],
  ["shell", "test_refund() {", "test_refund"],
  ["shell, spaced", "test_refund () {", "test_refund"],
  ["function keyword", "function test_refund {", "test_refund"],
  ["function keyword, exported", "export async function testRefund() {", "testRefund"],
  ["JavaScript test", 'test("shows the date", () => {});', "shows the date"],
  ["JavaScript it, single quotes", "  it('shows the date', () => {});", "shows the date"],
  ["JavaScript test, backquotes, next line", "test(\n  `shows the date`, () => {});", "shows the date"],
  ["JavaScript modifier and await", 'await t.test.only("shows the date", () => {});', "shows the date"],
  ["a name with pattern characters", 'it("costs $5 (or more)?", () => {});', "costs $5 (or more)?"],
];
test("each supported form declares a test", () => {
  for (const [form, source, name] of DECLARED) assert.equal(declaresTest("// first line\n" + source + "\n", name), true, form);
});

const NOT_DECLARED: [string, string, string][] = [
  ["the start of a longer name", "def test_text(): pass", "test_te"],
  ["the end of a longer name", "def test_text(): pass", "text"],
  ["a longer Go name", "func TestRefundDate(t *testing.T) {", "TestRefund"],
  ["a longer shell name", "my_test_refund() {", "test_refund"],
  ["part of a JavaScript title", 'it("shows the date", () => {});', "shows"],
  ["a Python comment", "# test_text: def test_text() comes later", "test_text"],
  ["a commented Python test", "# def test_text(): pass", "test_text"],
  ["a commented JavaScript test", '// test("is planned", () => {});', "is planned"],
  ["a call", "test_refund\ntest_text()", "test_text"],
  ["another JavaScript call", 'describe("shows the date", () => {});', "shows the date"],
  ["a pattern", 'it("costs 5", () => {});', "costs ."],
];
test("a comment, a call or a similar name declares no test", () => {
  for (const [form, source, name] of NOT_DECLARED) assert.equal(declaresTest(source + "\n", name), false, form);
});
