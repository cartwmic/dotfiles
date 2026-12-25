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

    def log(self, action="command"):
        rows = (self.home / "state/agent-ops/workflows.jsonl").read_text().splitlines()
        return [row for row in map(json.loads, rows) if row["action"] == action]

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
                           (["run", "--repo", "o/rules", "--base", "main", "--head", self.new], "full commit SHA"), (["run", "--checkout", "."], "--checkout PATH"),
                           (["run", "--faults", "f.json"], "agent-cases run")):
            self.assertIn(said, self.run_it(*args, code=1))
            self.assertEqual(self.log()[-1]["outcome"], "refused")
        self.assertFalse(self.started.exists())

    def test_a_list_that_cannot_be_used_is_named(self):
        self.commit("o/lists", "agent-cases/lead.json", json.dumps({**LIST, "cases": LIST["cases"][:1]}))
        self.assertIn("Not tried: o/lists agent-cases/lead.json: At least one case needs control: true", self.run_it("run", code=1))
        self.assertFalse(self.started.exists())


    def test_finished_building_jobs_are_taken_once_and_two_set_ups_are_compared(self):
        def ran(arm, job, run, outcome="pass", cost=3.0, minutes=20, tools=30, effort="low", utc="2026-12-20T00:00:00Z"):
            return {"utc": utc, "arm": arm, "case": job, "kgate_id": run, "outcome": outcome, "model": "m", "effort": effort, "seconds": minutes * 60, "cost_usd": cost, "parse": {"n_tool_calls": tools}}
        jobs = [ran("alone", "one", "a1"), ran("alone", "one", "a1"), ran("alone", "two", "a2"), ran("alone", "one", "a3", cost=4.0, effort="high"),
                ran("builder", "one", "b1", cost=1.0), ran("builder", "two", "b2", cost=1.0), ran("builder", "two", "b3", "fail", cost=1.0),
                ran("builder", "three", "b4", cost=9.0), ran("alone", "one", "x", "void"), ran("alone", "one", "y", "error")]
        trials, faults = self.home / "trials.jsonl", self.home / "faults.json"
        trials.write_text("\n".join(map(json.dumps, jobs)))
        faults.write_text(json.dumps({"a1": [], "a3": [], "b1": [], "b2": ["It drops the last line"], "b4": []}))
        take = ("take", str(trials), "--faults", str(faults), "--version", "v1")
        self.assertIn("7 jobs are now in the log. Left out, because nobody read their code for faults: a2", self.run_it(*take))
        first_take = self.log()[-1]
        self.assertEqual((first_take["outcome"], first_take["unread"], first_take["version"]), ("taken", ["a2"], "v1"))
        self.assertTrue(all(r["action_id"] == first_take["action_id"] and r["utc"] == "2026-12-20T00:00:00Z" for r in self.log("case")))
        faults.write_text(json.dumps({"a1": [], "a2": [], "a3": [], "b1": [], "b2": ["It drops the last line"], "b4": []}))
        self.assertIn("1 jobs are now in the log.", self.run_it(*take))
        self.assertEqual({r["run"]: r["outcome"] for r in self.log("case")}, {"a1": "right", "a2": "right", "a3": "right", "b1": "right", "b2": "wrong", "b3": "wrong", "b4": "right", "y": "no-answer"})
        # Comparing two set-ups keeps different thinking levels separate and counts paid no-answer runs in the cost.
        said = self.run_it("compare", "building-alone@m low", "building-builder")
        self.assertIn("2 of their cases are the same:", said)
        self.assertIn("building-alone (m low, v1): 2 of 2 right, 1 no answer; for each right answer $4.50, 30 min, 45 steps", said)
        self.assertIn("building-builder (m low, v1): 1 of 3 right; for each right answer $2.00, 40 min, 60 steps", said)
        self.assertIn("In these runs building-builder (m low, v1) was right less often, so it is not better at any price.", said)
        self.assertEqual(self.log()[-1]["agents"], ["building-alone@m low", "building-builder"])
        self.assertIn("building-alone (m low, v1)", self.log()[-1]["result"])
        # Two thinking levels of the same agent on the same commit can be compared directly.
        same_agent = self.run_it("compare", "building-alone@m low", "building-alone@m high")
        self.assertIn("1 of their cases are the same:", same_agent)
        self.assertIn("building-alone (m low, v1): 1 of 1 right, 1 no answer; for each right answer $6.00", same_agent)
        self.assertIn("building-alone (m high, v1): 1 of 1 right; for each right answer $4.00", same_agent)
        self.assertIn("No answered case of building-nobody", self.run_it("compare", "building-alone", "building-nobody", code=1))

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
const { compareAgents, gradeOf, keyOf, parseList, readClaude, report, shown, sideBySide, tally } = require(process.argv[1]);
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
const ran = (outcome, cost_usd, steps = 1) => ({ outcome, cost_usd, seconds: 10, steps });
const verdict = (old, now) => sideBySide(old, now).split("In these runs ")[1];
const [right, wrong] = [ran("right", 0.2), ran("wrong", 0.2)], cheap = ran("right", 0.1);
assert.equal(verdict([right], [cheap]), "the new version cost less and was right as often.");
assert.equal(verdict([right, wrong], [cheap, cheap]), "the new version cost less and was right more often.");
assert.equal(verdict([right, right], [cheap, ran("wrong", 0)]), "the new version was right less often, so it is not better at any price.");
assert.equal(verdict([cheap], [right]), "the new version was right as often and cost more.");
assert.equal(verdict([right], [right]), "no difference.");
assert.equal(verdict([ran("right", 0.1), ran("wrong", 0.2)], [ran("right", 0.3), ran("wrong", 0)]), "no difference.");
assert.equal(verdict([right], [ran("right", null)]), "no cost to compare.");
assert.equal(verdict([wrong], [ran("right", 0.25, null)]), "the new version was right more often; no cost to compare.");
assert.equal(sideBySide([wrong], [ran("right", 0.25, null)]).split("\n").slice(0, 2).join("|"), "  before: 0 of 1 right|  now: 1 of 1 right; for each right answer $0.25, 10 s, steps not known");
// Uneven run counts per case cannot make a worse version look right more often, nor make equal prices look cheaper.
const of = (c, o, cost = 0.2, extra = {}) => ({ case: c, outcome: o, cost_usd: cost, seconds: cost === null ? null : 10, steps: cost === null ? null : 1, ...extra });
assert.equal(verdict([...Array(2).fill(of("hard", "right")), ...Array(7).fill(of("hard", "wrong")), ...Array(3).fill(of("easy", "right"))],
  [...Array(3).fill(of("hard", "wrong", 0.1)), ...Array(3).fill(of("easy", "right", 0.1))]),
  "the new version was right less often, so it is not better at any price.");
assert.equal(verdict([of("big", "right", 3), of("big", "right", 3), of("big", "right", 3), of("small", "right", 0.3)],
  [of("big", "right", 3), of("small", "right", 0.3)]), "no difference.");
// Paid runs with no answer count in cost per right answer; an unpriced failure keeps known spend visible as "at least ...".
assert.equal(sideBySide([of("c", "no-answer", 0.5), of("c", "right", 0.1)], [of("c", "right", 0.2)]),
  "  before: 1 of 1 right, 1 no answer; for each right answer $0.60, 20 s, 2 steps\n  now: 1 of 1 right; for each right answer $0.20, 10 s, 1 step\n  In these runs the new version cost less and was right as often.");
const partial = sideBySide([of("c", "no-answer", null), of("c", "right", 2.5)], [of("c", "right", 3.0)]);
assert(partial.includes("at least $2.50 (1 without a known price), at least 10 s (1 without time), at least 1 step (1 without steps)"));
assert(partial.includes("In these runs no cost to compare."));
// A shared case where one side only had no-answer is named with its run count and cost and stops it from being called better.
const drop = compareAgents([
  { agent: "A", version: "v1", model: "m", effort: "low", ...of("one", "right", 1) },
  { agent: "A", version: "v1", model: "m", effort: "low", ...of("two", "right", 1) },
  { agent: "D", version: "v1", model: "m", effort: "low", ...of("one", "right", 0.5) },
  { agent: "D", version: "v1", model: "m", effort: "low", ...of("two", "no-answer", 0.1) },
], ["A", "D"]);
assert(drop.includes("2 of their cases are the same:"));
assert(drop.includes("D (m low, v1): 1 of 1 right, 1 no answer; for each right answer $0.60"));
assert(drop.includes("No graded answer: D (m low, v1) on two (1 no answer, $0.10)."));
assert(drop.includes("In these runs D (m low, v1) gave no graded answer on 1 shared case, so it is not better at any price."));
// compareAgents orders by utc, keeps review runs on the chosen set-up, supports multi-part @model@version, and uses main keys for listed agents.
const logRows = [
  { utc: "2026-12-24T00:00:00Z", agent: "a", why: "review", key: "k-main", case: "c1", version: "main111111", model: "opus", effort: "low", outcome: "no-answer", cost_usd: 0.4, seconds: 5, steps: 1 },
  { utc: "2026-12-24T00:01:00Z", agent: "a", why: "command", key: "k-main", case: "c1", version: "main111111", model: "opus", effort: "low", outcome: "right", cost_usd: 0.1, seconds: 5, steps: 1 },
  { utc: "2026-12-24T00:02:00Z", agent: "a", why: "review", key: "k-pr", case: "c1", version: "pr22222222", model: "opus", effort: "low", outcome: "wrong", cost_usd: 0.1, seconds: 5, steps: 1 },
  { utc: "2026-12-20T00:00:00Z", agent: "a", why: "building", key: "k-old", case: "c1", version: "old0000000", model: "opus", effort: "low", outcome: "wrong", cost_usd: 0.1, seconds: 5, steps: 1 },
  { utc: "2026-12-24T00:01:00Z", agent: "a", why: "command", key: "k-hi", case: "c1", version: "main111111", model: "opus", effort: "high", outcome: "wrong", cost_usd: 0.2, seconds: 5, steps: 1 },
  { utc: "2026-12-24T00:01:00Z", agent: "b", why: "command", key: "k-b", case: "c1", version: "main111111", model: "opus", effort: "low", outcome: "right", cost_usd: 0.2, seconds: 5, steps: 1 },
];
const live = { a: { version: "main111111", setups: [{ model: "opus", effort: "low", keys: ["k-main"] }] } };
assert(compareAgents(logRows, ["a", "b"], live).includes("a (opus low, main@main11111): 1 of 1 right, 1 no answer; for each right answer $0.50"));
assert(compareAgents(logRows, ["a@opus low@main111111", "b"]).includes("a (opus low, main11111): 1 of 1 right, 1 no answer; for each right answer $0.50"));
assert(compareAgents(logRows.slice(2), ["a@opus low", "b"]).includes("a (opus low, pr2222222): 0 of 1 right"));
// together() includes unchanged cases when at least one case changed, and stays silent when none changed.
const bothCases = [
  { agent: "lead", id: "c1", control: false, label: "m", old: "k1o", oldLabel: "m", now: "k1n" },
  { agent: "lead", id: "c2", control: true, label: "m", old: "k2", oldLabel: "m", now: "k2" },
];
const caseLog = [
  { run: "r", agent: "lead", case: "c1", key: "k1o", outcome: "right", cost_usd: 0.1, seconds: 5, steps: 1 },
  { run: "r", agent: "lead", case: "c1", key: "k1n", outcome: "right", cost_usd: 0.1, seconds: 5, steps: 1 },
  { run: "r", agent: "lead", case: "c2", key: "k2", outcome: "right", cost_usd: 1.0, seconds: 5, steps: 1 },
];
assert(report(bothCases, caseLog, "r", []).includes("before: 2 of 2 right; for each right answer $0.55"));
assert(!report([bothCases[1]], caseLog, "r", []).includes("all cases:"));
""", ROOT / "dot_local/share/agent-harness/agent_cases/cases.ts", json.dumps(LIST)], check=True, timeout=60)


if __name__ == "__main__":
    unittest.main()
