"""The agent-cases command as a person runs it, and scripts/render-review-brief. Real git with local remotes and a stand-in `t3`; no model.
The workflow it starts is in tests/t3-workflows/test_agent_cases_workflow.py.

    python3 tests/agent-cases/test_agent_cases.py -v
"""
import hashlib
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
        definition = {k: v for k, v in LIST.items() if k != "cases"}
        pins = [hashlib.sha256(json.dumps(["o/lists", "agent-cases/lead.json", definition, item],
                                          separators=(",", ":")).encode()).hexdigest() for item in LIST["cases"]]
        config.write_text(json.dumps({"repos": ["o/lists"], "installed": pins}))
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

    def test_one_private_case_in_a_new_repository_survives_restore(self):
        subprocess.run(["git", "init", "-q"], cwd=self.home, env=self.env, check=True)
        source = self.home / "case.json"
        source.write_text(json.dumps(dict(message_id="old", sentence="Send twelve cards.", evidence_at_time="No questions.",
                                          question="Does this need an owner decision?")))
        args = ("new", "--agent", "inbox", "--seat", "lead", "--from", str(source))
        first = json.loads(self.run_it(*args))
        self.assertEqual(first["owner"], "pending")
        self.assertEqual(first, json.loads(self.run_it(*args)))
        self.assertEqual(first["cases"], 1)
        self.assertFalse(self.started.exists())
        (self.home / ".config/agent-harness/agent-cases.json").unlink()
        (self.home / "AGENTS.md").write_text("Read the request.")
        self.run_it("run", "--agent", "inbox")
        self.assertIn("inbox", self.started.read_text())
        self.run_it("off")
        for verb in ("judge", "score"):
            self.assertEqual(json.loads(self.run_it(verb, "inbox", "--from", str(source)))["outcome"], "off")
        self.run_it("on")
        self.run_it("restore")
        self.assertEqual(json.loads(self.run_it("judge", "inbox", "--from", str(source)))["outcome"], "off")
        self.assertEqual(json.loads(self.run_it("status"))["checks"][0]["cases"], 1)
        self.assertNotIn("Send twelve cards", str(self.log()))

    def test_a_run_of_every_list_starts_one_workflow_for_the_thread_that_asked(self):
        self.assertIn("Started. The result comes as one message. Read t3 workflow show run-1", self.run_it("run"))
        args = self.started.read_text().splitlines()
        self.assertEqual(args[:4], ["workflow", "start", "agent-cases", "--key"])
        self.assertEqual(json.loads(args[-1]), {"why": "command", "notifyThreadId": "my-thread"})
        row = self.log()[-1]
        self.assertEqual((row["outcome"], row["started"], row["runs"]), ("started", "run-1", 6))

    def test_daily_uses_the_coordinator(self):
        # The result comes three seconds after the start, and the command ends after it.
        t3, log = self.home / "bin/t3", self.home / "state/agent-ops/workflows.jsonl"
        log.parent.mkdir(parents=True)
        row = json.dumps({"workflow": "agent-cases", "run": "run-1", "stage": "result", "action": "stage", "outcome": "done"})
        with t3.open("a") as script:
            print(f"(sleep 3; echo '{row}' >> '{log}') >/dev/null 2>&1 &", file=script)  # real-clock: the command is another process, and the result has to come after its start
        self.run_it("run", "--daily", "--all-models")
        self.assertEqual([row["action"] for row in map(json.loads, log.read_text().splitlines())], ["stage", "command"])
        self.assertIs(self.log()[-1]["daily"], True)
        args = self.started.read_text().splitlines()
        self.assertRegex(args[4], r"^daily-\d{4}-\d\d-\d\d$")
        self.assertEqual(json.loads(args[-1]), {"why": "daily", "allModels": True})

    def test_daily_is_only_for_main(self):
        for args in [("compare",), ("run", "--agent", "lead"), ("run", "--dry-run"),
                     ("run", "--repo", "o/rules", "--base", "a"*40, "--head", "b"*40)]:
            self.assertIn("agent-cases run --all-models --daily", self.run_it(*args, "--daily", code=1))
        self.assertFalse(self.started.exists())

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
        return json.loads(subprocess.run(["node", "-e", code, module], env=dict(self.env, CASE_CHECK_BIN=str(COMMAND.with_name("executable_agent-check"))),
                                         check=True, capture_output=True, text=True).stdout)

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
        said = self.run_it("run", code=1)
        self.assertIn("Not tried: o/lists agent-cases/lead.json: At least one case needs control: true", said)
        self.assertIn("No case was tried. Nothing was started.", said)
        self.assertNotIn("Every case has its three answers", said)
        self.assertEqual(self.log()[-1]["outcome"], "failed")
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
        # Comparing two fully named imported building set-ups shows per-job results and spend (including failures), then totals, with no verdict.
        alone_low, alone_high, builder_low = "building-alone:v1:m:low", "building-alone:v1:m:high", "building-builder:v1:m:low"
        said = self.run_it("compare", alone_low, builder_low)
        self.assertIn("2 shared building jobs:", said)
        self.assertIn("  one:\n    " + alone_low + ": 1 of 2 runs right, 1 no answer; $6.00, 40 min, 60 steps\n    " + builder_low + ": 1 of 1 run right; $1.00, 20 min, 30 steps", said)
        self.assertIn("  two:\n    " + alone_low + ": 1 of 1 run right; $3.00, 20 min, 30 steps\n    " + builder_low + ": 0 of 2 runs right; $2.00, 40 min, 60 steps", said)
        self.assertIn("Totals:\n  " + alone_low + ": 2 of 3 runs right, 1 no answer; total $9.00; for each right answer $4.50, 30 min, 45 steps\n  " + builder_low + ": 1 of 3 runs right; total $3.00; for each right answer $3.00, 60 min, 90 steps", said)
        self.assertIn("Only in one set-up (not counted): " + builder_low + ": three.", said)
        self.assertNotIn("better", said)
        self.assertEqual(self.log()[-1]["agents"], [alone_low, builder_low])
        self.assertIn(alone_low, self.log()[-1]["result"])
        # Two thinking levels of the same agent on the same version are distinct set-ups.
        same_agent = self.run_it("compare", alone_low, alone_high)
        self.assertIn("1 shared building job:", same_agent)
        self.assertIn(alone_low + ": 1 of 2 runs right, 1 no answer; total $6.00; for each right answer $6.00, 40 min, 60 steps", same_agent)
        self.assertIn(alone_high + ": 1 of 1 run right; total $4.00; for each right answer $4.00, 20 min, 30 steps", same_agent)
        self.assertIn("Only in one set-up (not counted): " + alone_low + ": two.", same_agent)
        # Missing or unknown set-up prints the imported building set-ups that have results and stops.
        missing = self.run_it("compare", "building-alone", builder_low, code=1)
        self.assertIn("Unknown building set-up: building-alone", missing)
        self.assertIn("Building set-ups with results:", missing)
        for name in (alone_low, alone_high, builder_low):
            self.assertIn(name, missing)
        self.assertIn("Building set-ups with results:", self.run_it("compare", code=1))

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
        for text in (first, fixes):
            brief = text.split("=== The design principles ===")[0]
            self.assertIn("command -v when permitted", brief)
            self.assertIn('git -C "{{repo}}" show h1:<folder>/', brief)
            self.assertIn("whole home", brief)


class Rules(unittest.TestCase):
    """agent_cases/cases.ts alone: no file, no command, no model."""

    def test_the_rules(self):
        subprocess.run(["node", "-e", r"""
const assert = require("node:assert/strict");
const { compareBuilding, gradeOf, changes, keyOf, parseList, readClaude, report, shown, tally } = require(process.argv[1]);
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
const warnRows = [
  ...Array(3).fill(row("r0", "k3", "right")),
  row("r1", "k1", "right"), row("r1", "k1", "wrong"), row("r1", "k1", "wrong"),
  ...Array(3).fill(row("r1", "k3b", "right")),
];
const entry = (extra) => ({ agent: "reviewer", id: "lost-rule", control: false, label: "m medium", old: "k3", oldLabel: "m medium", now: "k1", ...extra });
const scores = [...warnRows, row("r", "two", "right"), row("r", "two", "right"), row("r", "two", "wrong")];
assert.deepEqual(changes([entry({}), entry({now:"two"}), entry({agent:"b", now:"missing"}), entry({agent:"c", now:"k3"})], scores),
  {agents:["reviewer"], moved:[{agent:"reviewer", case:"lost-rule", model:"m medium", key:"k1", before:3, now:1}], chance:1});
const warned = report([entry({})], warnRows, "r1", []);
assert(warned.includes("Warning: reviewer, lost-rule, m medium misses a known fault more often than before (3 of 3 right before, 1 of 3 right now)."), warned);
assert(warned.includes("This blocks nothing."), warned);
assert(!warned.includes("Worse:"), warned);
const crossModel = report([entry({ oldLabel: "m high" })], warnRows, "r1", []);
assert(crossModel.includes("(3 of 3 right on m high before, 1 of 3 right now)."), crossModel);
for (const quiet of [entry({ now: "k3b" }), entry({ old: "k1", now: "k3b" }), entry({ old: "" }), entry({ now: "k3" })]) {
  assert(!report([quiet], warnRows, "r1", []).includes("Warning:"));
}
const ctrl = report([entry({ control: true })], warnRows, "r1", []);
assert(ctrl.includes("Worse: reviewer, lost-rule, m medium is a control case."));
assert(!ctrl.includes("Warning:"));
// compareBuilding reads only imported building rows, shows per-job results and spend even on 0 right / no-answer / no-grade / missing price, and gives no verdict.
const brow = (agent, job, outcome, cost, seconds = 10, steps = 1, extra = {}) =>
  ({ why: "building", agent, version: "v1", model: "m", effort: "low", case: job, outcome, cost_usd: cost, seconds, steps, ...extra });
const rows = [
  { why: "command", agent: "lead", version: "v1", model: "m", effort: "low", case: "one", outcome: "right", cost_usd: 0.1 },
  brow("building-A", "one", "no-answer", 0.5, 120, 2),
  brow("building-B", "one", "no-grade", null, null, null),
  brow("building-A", "two", "right", 1.0, 60, 4),
  brow("building-B", "two", "right", 0.4, 30, 1),
  brow("building-B", "two", "no-answer", null, 10, null),
];
const bothFailed = compareBuilding(rows.slice(0, 3), ["building-A:v1:m:low", "building-B:v1:m:low"]);
assert(bothFailed.includes("1 shared building job:"), bothFailed);
assert(bothFailed.includes("building-A:v1:m:low: 0 of 1 run right, 1 no answer; $0.50, 2 min, 2 steps"), bothFailed);
assert(bothFailed.includes("building-B:v1:m:low: 0 of 1 run right, 1 no grade; cost not known, time not known, steps not known"), bothFailed);
assert(bothFailed.includes("Totals:\n  building-A:v1:m:low: 0 of 1 run right, 1 no answer; total $0.50\n  building-B:v1:m:low: 0 of 1 run right, 1 no grade; total cost not known"), bothFailed);
assert(!bothFailed.includes("for each right answer"), bothFailed);
const mixed = compareBuilding(rows, ["building-A:v1:m:low", "building-B:v1:m:low"]);
assert(mixed.includes("building-B:v1:m:low: 1 of 3 runs right, 1 no answer, 1 no grade; total at least $0.40 (2 without a known price); for each right answer at least $0.40 (2 without a known price), at least 40 s (1 without time), at least 1 step (2 without steps)"), mixed);
assert(!mixed.includes("lead:v1:m:low"), mixed);
assert.throws(() => compareBuilding(rows, ["lead:v1:m:low", "building-A:v1:m:low"]), /Building set-ups with results:\nbuilding-A:v1:m:low\nbuilding-B:v1:m:low/);
""", ROOT / "dot_local/share/agent-harness/agent_cases/cases.ts", json.dumps(LIST)], check=True, timeout=60)


if __name__ == "__main__":
    unittest.main()
