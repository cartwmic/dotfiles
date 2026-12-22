"""Black-box test for the examples and closeout parts of dot_local/bin/executable_change. A scratch HOME, state folder and Git repository are used,
with the real change and agent-report commands. The repository is personal, so no owner card and no T3 database are read.

    python3 tests/change-closeout/test_change_closeout.py -v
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
EXAMPLES = ["You can ask for a refund by text.", "You see the refund date."]


class ChangeCloseout(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="change-closeout-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / ".local/bin"
        self.bin.mkdir(parents=True)
        for name in ("change", "agent-report", "agent-refuse"):
            shutil.copy2(ROOT / f"dot_local/bin/executable_{name}", self.bin / name)
        kit = self.dir / "kit-bin"  # the agent-kit wrapper comes first on PATH and must pass each command on
        kit.mkdir()
        shutil.copy2(ROOT / "dot_local/share/agent-kit/bin/executable_change", kit / "change")
        (kit / "change").chmod(0o755)  # chezmoi sets this from the executable_ prefix; the source file does not have it
        harness = self.dir / ".local/share/agent-harness"
        harness.parent.mkdir()
        harness.symlink_to(ROOT / "dot_local/share/agent-harness")
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.state = self.dir / "state"
        self.env = {"PATH": f"{kit}:{self.bin}:{os.environ['PATH']}", "HOME": str(self.dir), "XDG_STATE_HOME": str(self.state),
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        self.git("init", "-q")
        (self.repo / "test_refund.py").write_text("def test_text(): pass\nclass Dates:\n    async def test_date(self): pass\n# test_planned: def test_planned() comes later\n")
        (self.repo / "refund.test.ts").write_text('  it("shows the refund date", () => {});\n// test("is planned", () => {});\n')
        self.git("add", ".")
        self.git("commit", "-qm", "tests")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, timeout=30)

    def land(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def change(self, *args, ok=True):
        result = subprocess.run(["change", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return result.stdout if ok else result.stderr

    def read(self, name):
        return json.loads((self.repo / name).read_text())

    def save(self, name, value):
        (self.repo / name).write_text(json.dumps(value))

    def rows(self, path):
        path = self.state / path
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def intent(self, **patch):
        record = {"repo": "cartwmic/scratch", "source": "owner-1", "lines": ["1. Refunds by text."], "exclusions": [],
                  "plane": "Plane: AGENT-1", "design": "design: skipped small change", "exceptions": [], "examples": EXAMPLES}
        record.update(patch)
        self.save("intent.json", {key: value for key, value in record.items() if value is not None})

    def filled(self):
        self.intent()
        self.change("intent")
        self.change("closeout")
        out = self.read("closeout.json")
        out["asked"] = [{"words": "let me text for a refund", "proof": "Sent a text, got the refund", "not_done": ""}]
        out["lines"][0]["proof"] = "Sent a text, got the refund"
        for row, name in zip(out["examples"], ("test_text", "test_date")):
            row.update(test="test_refund.py::" + name, proof="Read the reply")
        out["friction"] = "the refund sandbox was down"
        return out

    def test_brief_opens_with_the_examples(self):
        self.intent()
        self.change("intent")
        brief = self.change("brief").splitlines()
        self.assertIn("Write a test for each sentence", brief[0])
        self.assertEqual(brief[1:5], [*EXAMPLES, "Owner lines", "1. Refunds by text."])

    def test_a_new_intent_needs_examples(self):
        for examples in (None, [], [""], ["two\nlines"]):
            with self.subTest(examples=examples):
                self.intent(examples=examples)
                self.assertRegex(self.change("intent", ok=False), "example")

    def test_an_intent_approved_without_examples_keeps_its_hash(self):
        self.intent(examples=None)
        record = self.read("intent.json")
        old = hashlib.sha256(json.dumps(record, separators=(",", ":")).encode()).hexdigest()
        self.save("intent.json", {**record, "sha256": old, "card": ""})
        self.assertIn(old, self.change("intent"))
        self.assertEqual(self.change("brief").splitlines()[0], "1. Refunds by text.")

    def test_closeout_reports_the_ask_and_logs_friction_once(self):
        out = self.filled()
        out["lines"][0].update(proof="", not_done="Moved to AGENT-2")
        self.save("closeout.json", out)
        self.land()
        report = self.change("closeout")
        self.assertIn("Done: let me text for a refund", report)
        self.assertIn("NOT DONE: 1. Refunds by text.\n  Moved to AGENT-2", report)
        self.assertIn("Not done: 1", report)
        self.assertIn("already closed out", self.change("closeout", ok=False))
        (friction,) = self.rows("agent-harness/agent-reports.jsonl")
        self.assertEqual((friction["stage"], friction["message"]), ("closeout", "cartwmic/scratch: the refund sandbox was down"))
        closed = [row for row in self.rows("coordinator/actions.jsonl") if row["action"] == "change-closeout"]
        self.assertEqual([row["outcome"] for row in closed], ["ok", "ok", "refused"])
        self.assertEqual(closed[1]["not_done"], 1)

    def test_closeout_refuses_gaps(self):
        good = self.filled()
        self.land()
        cases = {
            "owner's words": lambda o: o["asked"][0].update(words=""),
            "into asked": lambda o: o.update(asked=[]),
            "exactly one of proof": lambda o: o["lines"][0].update(proof=""),
            "exactly one of": lambda o: o["asked"][0].update(not_done="also not done"),
            "lines must repeat": lambda o: o.update(lines=[]),
            "examples must repeat": lambda o: o["examples"].pop(),
            "path::name": lambda o: o["examples"][0].update(test="test_refund.py"),
            "No test test_refund.py::test_gone": lambda o: o["examples"][0].update(test="test_refund.py::test_gone"),
            "No test test_refund.py::test_te ": lambda o: o["examples"][0].update(test="test_refund.py::test_te"),
            "No test test_refund.py::test_planned": lambda o: o["examples"][0].update(test="test_refund.py::test_planned"),
            "friction": lambda o: o.update(friction=" "),
            "another intent": lambda o: o.update(intent="0" * 64),
        }
        for message, spoil in cases.items():
            with self.subTest(message):
                bad = json.loads(json.dumps(good))
                spoil(bad)
                self.save("closeout.json", bad)
                self.assertIn(message, self.change("closeout", ok=False))
        self.assertEqual(self.rows("agent-harness/agent-reports.jsonl"), [])

    def test_closeout_waits_for_the_tests_to_land(self):
        self.save("closeout.json", self.filled())
        self.assertIn("origin/main", self.change("closeout", ok=False))
        self.land()
        self.assertIn("Not done: 0", self.change("closeout"))

    def test_a_named_test_in_another_language_counts_and_a_commented_one_does_not(self):
        out = self.filled()
        self.land()
        out["examples"][1]["test"] = "refund.test.ts::is planned"
        self.save("closeout.json", out)
        self.assertIn("No test refund.test.ts::is planned", self.change("closeout", ok=False))
        out["examples"][1]["test"] = "refund.test.ts::shows the refund date"
        self.save("closeout.json", out)
        self.assertIn("Not done: 0", self.change("closeout"))

    def test_a_closeout_whose_friction_cannot_be_logged_is_not_kept(self):
        self.save("closeout.json", {**self.filled()})
        self.land()
        (self.state / "agent-harness").mkdir()
        (self.state / "agent-harness/agent-reports.jsonl").mkdir()
        self.assertIn("agent-report", self.change("closeout", ok=False))
        self.assertEqual(list((self.state / "coordinator/closeouts").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
