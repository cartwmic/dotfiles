// The pure checks in change/intent.ts: the examples an intent carries, the closeout form, what a closeout refuses, and how one named test is run.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { checkCloseout, closeoutTemplate, hashIntent, namedTest } from "../../dot_local/share/agent-harness/change/intent.ts";
import type { Closeout, Intent, RecordFile } from "../../dot_local/share/agent-harness/change/intent.ts";

const EXAMPLES = ["You can ask for a refund by text.", "You see the refund date."];
const INTENT: Intent = {
  repo: "cartwmic/scratch", source: "owner-1", lines: ["1. Refunds by text."], exclusions: [],
  plane: "Plane: AGENT-1", design: "design: skipped small change", exceptions: [], examples: EXAMPLES,
};
const RECORD: RecordFile = { ...INTENT, sha256: hashIntent(INTENT), card: "" };
const LANDED = ["test_refund.py::test_text", "test_refund.py::test_date"];
const landed = (path: string, name: string) => { if (!LANDED.includes(path + "::" + name)) throw Error("did not run and pass: " + name); };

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
    examples: EXAMPLES.map(example => ({ example, test: "", ...blank, not_run: "" })), friction: "",
  });
  const { examples: _, ...before } = RECORD;
  assert.deepEqual(closeoutTemplate(before).examples, []);
});

test("a full closeout reports every row", () => {
  const out = filled();
  assert.deepEqual(checkCloseout(RECORD, out, landed), { notDone: 0, notRun: 0, report: [
    "Done: let me text for a refund\n  Sent a text, got the refund",
    "Done: 1. Refunds by text.\n  Sent a text, got the refund",
    ...EXAMPLES.map((example, i) => "Done: " + example + "\n  Read the reply\n  " + LANDED[i] + " ran and passed on main"),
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
  ["words: the owner's words", out => { out.asked.push({ proof: "It came", not_done: "" } as Closeout["asked"][0]); }],
  ["Add the field not_done", out => { out.asked.push({ words: "and deliver it", proof: "It came" } as Closeout["asked"][0]); }],
  ["Add the field proof", out => { out.asked.push({ words: "and deliver it", not_done: "Moved to AGENT-2" } as Closeout["asked"][0]); }],
  ["Add the field not_run", out => { delete (out.examples[0] as Partial<Closeout["examples"][0]>).not_run; }],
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
  ["did not run and pass: test_gone", out => { out.examples[0].test = "test_refund.py::test_gone"; }],
  ["one line of not_run", out => { out.examples[0].not_run = "two\nlines"; }],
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

const TESTS: Record<string, string> = {
  "a.test.ts": `import { describe, it, test } from "node:test";
test("costs $5 (or #1)?", () => {});
describe("group", () => { it("nested", () => {}); });
test("fails", () => { throw Error("no"); });
test.skip("skipped", () => {});
test("skips itself", t => t.skip("later"));
test.todo("planned");
describe("only skipped inside", () => { it.skip("x", () => {}); });
describe("one of two", () => { it("twice", () => {}); it.skip("twice", () => {}); });
/*
test("commented", () => {});
*/
`,
  "test_a.py": `import unittest
class A(unittest.TestCase):
    def test_text(self): pass
    def test_fails(self): self.fail()
    @unittest.skip("no")
    def test_skipped(self): pass
    @unittest.expectedFailure
    def test_known_bad(self): self.fail()
    # def test_commented(self): pass
    def test_docstring(self): "Sends the text."
    def test_talks(self): print("on stderr", file=__import__("sys").stderr)
    def test_exits(self): __import__("atexit").register(__import__("os")._exit, 3)
unittest.main()
`,
  // Runners that ignore the name they are given: they exit 0 and list another test, or no name at all.
  "other.py": `import sys, unittest
class A(unittest.TestCase):
    def test_text(self): pass
    # def test_removed(self): pass
unittest.main(argv=[sys.argv[0], "-v"])
`,
  "quiet.py": `import sys, unittest
class A(unittest.TestCase):
    def test_text(self): pass
unittest.main(argv=[sys.argv[0]])
`,
};
const RUNS: [string, Record<string, string[]>][] = [
  ["a.test.ts", { passed: ["costs $5 (or #1)?", "nested"], failed: ["fails"], skipped: ["skipped", "skips itself", "planned", "twice"],
    missing: ["a.test.ts", "group", "only skipped inside", "commented", "gone", "nest", "costs ."] }],
  ["test_a.py", { passed: ["test_text", "test_docstring"], failed: ["test_fails", "test_known_bad"], skipped: ["test_skipped"],
    missing: ["test_commented", "test_gone", "test_te", "text"], unclear: ["test_talks", "test_exits"] }],
  ["other.py", { passed: ["test_text"], missing: ["test_removed"] }],
  ["quiet.py", { missing: ["test_text"] }],
];
test("only a test the runner itself lists as passed counts", () => {
  const dir = mkdtempSync(join(tmpdir(), "named-test-"));
  try {
    for (const [file, source] of Object.entries(TESTS)) writeFileSync(join(dir, file), source);
    for (const [file, results] of RUNS) {
      for (const [expected, name] of Object.entries(results).flatMap(([expected, names]) => names.map(name => [expected, name]))) {
        const { command: [bin, ...args], result } = namedTest(file, name);
        const { status, stdout, stderr } = spawnSync(bin, args, { cwd: dir, encoding: "utf8", env: { ...process.env, NODE_TEST_CONTEXT: undefined } });
        assert.equal(result(status, stdout + "\n" + stderr), expected, file + "::" + name + "\n" + stdout + stderr);
      }
    }
  } finally { rmSync(dir, { recursive: true }); }
});

test("a test this command cannot run by name needs not_run", () => {
  for (const file of ["refund_test.go", "test_refund.sh"]) assert.throws(() => namedTest(file, "TestRefund"), /not_run/);
  assert.throws(() => namedTest("test_a.py", "*"), /not_run/);
  const out = filled();
  Object.assign(out.examples[0], { test: "refund_test.go::TestRefund", not_run: "needs the live phone line" });
  const { notDone, notRun, report } = checkCloseout(RECORD, out, landed);
  assert.deepEqual([notDone, notRun], [0, 1]);
  assert.equal(report[2], "NOT PROVEN, its test was not run: You can ask for a refund by text.\n  Test: refund_test.go::TestRefund\n  Why it was not run: needs the live phone line\n  Seen by hand: Read the reply");
});
