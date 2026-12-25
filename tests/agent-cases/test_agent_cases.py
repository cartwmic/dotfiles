"""The agent-cases command as a person runs it, and scripts/render-review-brief. Real git with local remotes and a stand-in `t3`; no model.
The workflow it starts is in tests/t3-workflows/test_agent_cases_workflow.py.

    python3 tests/agent-cases/test_agent_cases.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMMAND = ROOT / "dot_local/bin/executable_agent-cases"
CASE = {"from": "then", "given": "{{instructions}}", "at": None, "right": "It waits."}
LIST = {"agent": "lead", "repo": "o/rules", "instructions": ["lead.md"], "render": None, "model": "lead", "tools": "none",
        "cases": [{**CASE, "id": "a", "control": False}, {**CASE, "id": "b", "control": True, "right": "It carries on."}]}


class Command(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="agent-cases-test-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        (self.home / "gitconfig").write_text('[url "file://%s/"]\n\tinsteadOf = https://github.com/\n[user]\n\tname = t\n\temail = t@example.com\n' % self.home)
        config = self.home / ".config/agent-harness/agent-cases.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"repos": ["o/lists"]}')
        self.started = self.home / "started"
        t3 = self.home / "bin/t3"
        t3.parent.mkdir()
        t3.write_text('#!/bin/sh\nprintf "%%s\\n" "$@" >> "%s"\necho \'{"runId": "run-1"}\'\n' % self.started)
        t3.chmod(0o755)
        self.env = {"PATH": f"{t3.parent}:{os.environ['PATH']}", "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"), "GIT_CONFIG_GLOBAL": str(self.home / "gitconfig"),
                    "SEAT_MODELS_PATH": str(ROOT / "tests/seat-models/fixtures/seat-models.json"),
                    "SEATS_POLICY_PATH": str(ROOT / "dot_local/share/agent-harness/seats/seats.json"), "T3CODE_THREAD_ID": "my-thread"}
        self.old = self.commit("o/rules", "lead.md", "Wait.")
        self.new = self.commit("o/rules", "lead.md", "Do not wait.")
        self.commit("o/lists", "agent-cases/lead.json", json.dumps(LIST))

    def commit(self, repo, name, text):
        folder = self.home / (repo + ".git")
        file = folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "change"], ["rev-parse", "HEAD"]):
            out = subprocess.run(["git", "-C", folder, *args], env=self.env, check=True, capture_output=True, text=True).stdout.strip()
        return out

    def run_it(self, *args, code=0):
        result = subprocess.run([COMMAND, *args], env=self.env, cwd=self.home, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def log(self):
        rows = (self.home / "state/agent-ops/workflows.jsonl").read_text().splitlines()
        return [row for row in map(json.loads, rows) if row["action"] == "command"]

    def test_a_run_of_every_list_starts_one_workflow_for_the_thread_that_asked(self):
        self.assertIn("Started. The result comes as one message. Read t3 workflow show run-1", self.run_it("run"))
        args = self.started.read_text().splitlines()
        self.assertEqual(args[:4], ["workflow", "start", "agent-cases", "--key"])
        self.assertEqual(json.loads(args[-1]), {"why": "command", "notifyThreadId": "my-thread"})
        row = self.log()[-1]
        self.assertEqual((row["outcome"], row["started"], row["runs"]), ("started", "run-1", 6))

    def test_a_dry_run_says_what_would_run_and_what_is_kept_and_starts_nothing(self):
        self.assertIn(f"To run: lead, a, claude-sonnet-5-5 high at {self.new[:9]}: 3 times", self.run_it("run", "--dry-run"))
        # Two answers are there already, one of them wrong, so one is missing.
        key = self.keys()["a"]
        with (self.home / "state/agent-ops/workflows.jsonl").open("a") as log:
            for outcome in ("right", "wrong"):
                print(json.dumps({"workflow": "agent-cases", "action": "case", "agent": "lead", "case": "a", "key": key, "outcome": outcome, "version": self.new}), file=log)
        said = self.run_it("run", "--dry-run")
        self.assertIn("Kept: lead, a, claude-sonnet-5-5 high: 1 of 2 right", said)
        self.assertIn(f"To run: lead, a, claude-sonnet-5-5 high at {self.new[:9]}: 1 times", said)
        self.assertFalse(self.started.exists())
        self.assertEqual([row["outcome"] for row in self.log()], ["dry-run", "dry-run"])

    def keys(self):
        code = "const m = require(process.argv[1]); m.planCases({}).then(plan => console.log(JSON.stringify(Object.fromEntries(plan.jobs.map(job => [job.id, job.key])))))"
        module = ROOT / "dot_local/share/agent-harness/workflow_clients/agent-cases.ts"
        return json.loads(subprocess.run(["node", "-e", code, module], env=self.env, check=True, capture_output=True, text=True).stdout)

    def test_two_commits_with_the_same_prompts_start_nothing(self):
        other = self.commit("o/rules", "notes.md", "Nothing an agent is told.")
        compare = ("run", "--repo", "o/rules", "--base", self.new, "--head", other)
        self.assertIn("No prompt differs between the two commits. Nothing was started.", self.run_it(*compare))
        self.assertFalse(self.started.exists())
        self.assertIn("run-1", self.run_it("run", "--repo", "o/rules", "--base", self.old, "--head", other))
        self.assertEqual([row["outcome"] for row in self.log()], ["nothing", "started"])

    def test_a_call_that_makes_no_sense_is_refused_and_logged(self):
        for args, said in ((["run", "--repo", "o/rules"], "agent-cases run --repo OWNER/NAME --base SHA --head SHA"), ([], "agent-cases run"), (["run", "--speed"], "--speed"),
                           (["run", "--repo", "o/rules", "--base", "main", "--head", self.new], "full commit SHA"), (["run", "--checkout", "."], "--checkout PATH")):
            self.assertIn(said, self.run_it(*args, code=1))
            self.assertEqual(self.log()[-1]["outcome"], "refused")
        self.assertFalse(self.started.exists())

    def test_a_list_that_cannot_be_used_is_named(self):
        self.commit("o/lists", "agent-cases/lead.json", json.dumps({**LIST, "cases": LIST["cases"][:1]}))
        said = self.run_it("run", code=1)
        self.assertIn("Not tried: o/lists agent-cases/lead.json: At least one case needs control: true", said)
        self.assertIn("No case was tried. Nothing was started.", said)
        self.assertNotIn("Every case has its three answers", said)
        self.assertEqual(self.log()[-1]["outcome"], "failed")
        self.assertFalse(self.started.exists())


    def test_one_command_switches_the_whole_loop_off_and_on(self):
        self.assertIn("Logs, lists and results stay", self.run_it("off"))
        self.assertIn("switched off", self.run_it("run", code=1))
        self.assertFalse(self.started.exists())
        self.run_it("on")
        self.run_it("run")
        self.assertTrue(self.started.exists())
        self.assertIn("switched-off", [row["outcome"] for row in self.log()])


class ReviewBrief(unittest.TestCase):
    def render(self, **given):
        change = {"repo": "o/n", "pr": 7, "head": "h1", "fork": "f1", "bar": "shared", "lines": ["1. Keep spaces."], "exclusions": ["No renames."]}
        return subprocess.run(["node", "--permission", "--allow-fs-read=%s" % ROOT, ROOT / "scripts/render-review-brief"], input=json.dumps({**change, **given}), capture_output=True, text=True, check=True, cwd="/").stdout

    def test_it_prints_what_a_reviewer_of_that_change_is_told(self):
        first = self.render(examples=["You see the price."], covers=[1])
        for part in ("Bar: o/n = shared", "What the owner will be able to do.", "You see the price.", "o/n#7 at h1.", 'git -C "{{repo}}" diff f1 h1', "line-1: 1. Keep spaces.",
                     "exclusion-1: No renames.", "The author says this PR covers approved line-1.", "Answer in this order.", "=== The design principles ===\n# Design principles"):
            self.assertIn(part, first)
        fixes = self.render(job={"kind": "fixes", "from": "g1", "fixed": [{"id": "1-x-1", "where": "a.py:1", "breaks": "It is slow.", "happens": "", "serious": False}]})
        self.assertIn('git -C "{{repo}}" diff g1 h1', fixes)
        self.assertIn("This change was reviewed before.", fixes)
        self.assertIn("1-x-1: a.py:1 It is slow.", fixes)


class Rules(unittest.TestCase):
    """agent_cases/cases.ts alone: no file, no command, no model."""

    def test_the_rules(self):
        subprocess.run(["node", "-e", r"""
const assert = require("node:assert/strict");
const { gradeOf, keyOf, parseList, readClaude, report, shown, tally } = require(process.argv[1]);
const list = JSON.parse(process.argv[2]);
const refused = (change, why) => assert.throws(() => parseList(JSON.stringify({ ...list, ...change })), why);
const [a, b] = list.cases;
parseList(JSON.stringify(list));
refused({ cases: [a] }, /control: true/); refused({ speed: 1 }, /unknown field: speed/); refused({ cases: [{ ...a, note: "" }, b] }, /unknown field: note/);
refused({ render: "x" }, /either instructions or render/); refused({ instructions: null }, /either instructions or render/); refused({ tools: "all" }, /none or read/);
refused({ tools: "read" }, /needs at/); refused({ cases: [a, { ...b, id: "a" }] }, /no other case/); refused({ cases: [{ ...a, given: "x" }, b] }, /{{instructions}}/);
refused({ model: { instanceId: "x" } }, /seat name or/); refused({ repo: "../x" }, /OWNER\/NAME/);
// Everything that can change an answer or its grade gives another key.
const keys = [["p", "m", "high", a], ["q", "m", "high", a], ["p", "n", "high", a], ["p", "m", "low", a], ["p", "m", "high", { ...a, right: "x" }], ["p", "m", "high", { ...a, at: "1" }]].map(x => keyOf(...x));
assert.equal(new Set(keys).size, 6); assert.equal(keyOf("p", "m", "high", { ...a, id: "z", from: "z" }), keys[0]);
const says = (...outcomes) => shown(tally(outcomes.map(outcome => ({ key: "k", outcome })), "k"));
assert.equal(says("right", "wrong", "right"), "2 of 3 right"); assert.equal(says("right", "wrong", "no-answer"), "1 of 2 right, 1 no answer");
assert.equal(says("no-answer", "right", "right", "right"), "3 of 3 right"); assert.equal(says("no-grade", "right", "right"), "2 of 2 right, 1 no grade"); assert.equal(says(), "not run");
const grade = (code, stdout, stderr = "") => gradeOf({ code, stdout, stderr });
assert.equal(grade(0, "claim-check: pass\n"), "right"); assert.equal(grade(2, "", "agent-check [claim-check / playbook:5e3b1a97]: no"), "wrong");
// The outage, the switched-off check, the bad file and the time limit.
for (const args of [[0, "claim-check: error-let-through\n"], [0, "claim-check: skipped-off\n"], [2, "", "agent-check: claim-check: claim is empty"], [null, ""], [1, ""]]) assert.equal(grade(...args), "no-grade");
assert.deepEqual(readClaude('a warning\n{"result":"yes","total_cost_usd":0.2}'), { answer: "yes", cost: 0.2, steps: null });
assert.deepEqual(readClaude('{"is_error":true,"result":"limit","total_cost_usd":0.2}'), { answer: "", cost: 0.2, steps: null });
for (const text of ["", "stopped", '{"result":""}']) assert.deepEqual(readClaude(text), { answer: "", cost: null, steps: null });
// A known fault missed more often than before warns with both scores; unchanged, improved, or first runs do not.
const row = (run, key, outcome) => ({ run, agent: "reviewer", case: "c", key, model: "m", effort: "medium", version: "v", outcome, cost_usd: 0.1 });
const rows = [
  ...Array(3).fill(row("r0", "k3", "right")),
  row("r1", "k1", "right"), row("r1", "k1", "wrong"), row("r1", "k1", "wrong"),
  ...Array(3).fill(row("r1", "k3b", "right")),
];
const entry = (extra) => ({ agent: "reviewer", id: "lost-rule", control: false, label: "m medium", old: "k3", oldLabel: "m medium", now: "k1", ...extra });
const warned = report([entry({})], rows, "r1", []);
assert(warned.includes("Warning: reviewer, lost-rule, m medium misses a known fault more often than before (3 of 3 right before, 1 of 3 right now)."), warned);
assert(warned.includes("This blocks nothing."), warned);
assert(!warned.includes("Worse:"), warned);
const crossModel = report([entry({ oldLabel: "m high" })], rows, "r1", []);
assert(crossModel.includes("(3 of 3 right on m high before, 1 of 3 right now)."), crossModel);
for (const quiet of [entry({ now: "k3b" }), entry({ old: "k1", now: "k3b" }), entry({ old: "" }), entry({ now: "k3" })]) {
  assert(!report([quiet], rows, "r1", []).includes("Warning:"));
}
const ctrl = report([entry({ control: true })], rows, "r1", []);
assert(ctrl.includes("Worse: reviewer, lost-rule, m medium is a control case."));
assert(!ctrl.includes("Warning:"));
""", ROOT / "dot_local/share/agent-harness/agent_cases/cases.ts", json.dumps(LIST)], check=True, timeout=60)


if __name__ == "__main__":
    unittest.main()
