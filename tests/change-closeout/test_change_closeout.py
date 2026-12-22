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
    @classmethod
    def setUpClass(cls):
        """One home with the commands and one repository; each test works in its own copy."""
        cls.base = Path(tempfile.mkdtemp(prefix="change-closeout-base-"))
        cls.addClassCleanup(shutil.rmtree, cls.base, True)
        cls.place(cls, cls.base)
        cls.bin.mkdir(parents=True)
        for name in ("change", "agent-report", "agent-refuse"):
            shutil.copy2(ROOT / f"dot_local/bin/executable_{name}", cls.bin / name)
        kit = cls.base / "kit-bin"  # the agent-kit wrapper comes first on PATH and must pass each command on
        kit.mkdir()
        shutil.copy2(ROOT / "dot_local/share/agent-kit/bin/executable_change", kit / "change")
        (kit / "change").chmod(0o755)  # chezmoi sets this from the executable_ prefix; the source file does not have it
        harness = cls.base / ".local/share/agent-harness"
        harness.parent.mkdir()
        harness.symlink_to(ROOT / "dot_local/share/agent-harness")
        cls.repo.mkdir()
        cls.git(cls, "init", "-q")
        cls.git(cls, "remote", "add", "origin", "https://github.com/cartwmic/scratch.git")
        (cls.repo / "test_refund.py").write_text("import unittest\nclass Refund(unittest.TestCase):\n    def test_text(self): pass\n    def test_date(self): pass\nunittest.main()\n")
        (cls.repo / "refund.test.ts").write_text('import { test } from "node:test";\ntest("shows the refund date", () => {});\n/*\ntest("is planned", () => {});\n*/\ntest.skip("is skipped", () => {});\ntest("fails", () => { throw Error("no"); });\n')
        (cls.repo / "own_name.py").write_text("import sys, unittest\nclass A(unittest.TestCase):\n    def test_other(self): pass\nunittest.main(argv=[sys.argv[0], '-v'])\n")
        cls.git(cls, "add", ".")
        cls.git(cls, "commit", "-qm", "tests")

    def setUp(self):
        home = Path(tempfile.mkdtemp(prefix="change-closeout-test-"))
        self.addCleanup(shutil.rmtree, home, True)
        shutil.copytree(self.base, home, symlinks=True, dirs_exist_ok=True)
        self.place(home)

    def place(self, home):
        self.dir, self.bin, self.repo, self.state = home, home / ".local/bin", home / "repo", home / "state"
        self.env = {"PATH": f"{home}/kit-bin:{self.bin}:{os.environ['PATH']}", "HOME": str(home), "XDG_STATE_HOME": str(self.state),
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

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

    def closed_intent(self, source="owner-1"):
        """An intent and its filled form: returns what the form says."""
        self.intent(source=source)
        self.change("intent")
        self.assertIn(str(self.form()), self.change("closeout"))
        out = self.read(self.form())
        out["asked"] = [{"words": "let me text for a refund", "proof": "Sent a text, got the refund", "not_done": ""}]
        out["lines"][0]["proof"] = "Sent a text, got the refund"
        for row, name in zip(out["examples"], ("test_text", "test_date")):
            row.update(test="test_refund.py::" + name, proof="Read the reply")
        out["friction"] = "the refund sandbox was down"
        self.save(self.form(), out)
        return out

    def form(self):
        """Outside the checkout, because it holds the owner's words."""
        return self.state / "coordinator/closeouts" / (self.read("intent.json")["sha256"] + ".json")

    def friction(self):
        return [(row["run"], row["stage"], row["message"]) for row in self.rows("agent-harness/agent-reports.jsonl")]

    def test_brief_opens_with_the_examples(self):
        self.intent()
        self.change("intent")
        brief = self.change("brief").splitlines()
        self.assertIn("Write a test for each sentence", brief[0])
        self.assertEqual(brief[1:5], [*EXAMPLES, "Owner lines", "1. Refunds by text."])

    def test_a_new_intent_needs_examples(self):
        self.intent(examples=None)
        self.assertIn("Add examples to intent.json", self.change("intent", ok=False))

    def test_an_intent_approved_without_examples_keeps_its_hash(self):
        self.intent(examples=None)
        record = self.read("intent.json")
        old = hashlib.sha256(json.dumps(record, separators=(",", ":")).encode()).hexdigest()
        self.save("intent.json", {**record, "sha256": old, "card": ""})
        self.assertIn(old, self.change("intent"))
        self.assertEqual(self.change("brief").splitlines()[0], "1. Refunds by text.")

    def test_two_closeouts_in_a_row_each_report_and_log_friction_once(self):
        self.land()
        for source in ("owner-1", "owner-2"):
            out = self.closed_intent(source)
            out["lines"][0].update(proof="", not_done="Moved to AGENT-2")
            self.save(self.form(), out)
            report = self.change("closeout")
            self.assertIn("Done: let me text for a refund", report)
            self.assertIn("NOT DONE: 1. Refunds by text.\n  Moved to AGENT-2", report)
            self.assertIn("Not done: 1", report)
            self.assertIn("already closed out", self.change("closeout", ok=False))
            self.assertEqual(self.friction()[-1], (out["intent"], "closeout", "cartwmic/scratch: the refund sandbox was down"))
        self.assertEqual(len(self.friction()), 2)
        self.assertEqual(sorted(path.name for path in self.repo.iterdir()), [".git", "intent.json", "own_name.py", "refund.test.ts", "test_refund.py"])
        closed = [row for row in self.rows("coordinator/actions.jsonl") if row["action"] == "change-closeout"]
        self.assertEqual([row["outcome"] for row in closed], ["ok", "ok", "refused"] * 2)
        self.assertEqual(closed[1]["not_done"], 1)

    def at_the_log_line(self, script):
        """Run one closeout with this JavaScript in place of the write of its log line; write() does the real one."""
        hook = self.dir / "hook.js"
        hook.write_text("const fs = require('node:fs'); const real = fs.appendFileSync; delete process.env.NODE_OPTIONS;\n"
                        "fs.appendFileSync = (...args) => { const write = () => real(...args); " + script + " };\n")
        return subprocess.run(["change", "closeout"], cwd=self.repo, env={**self.env, "NODE_OPTIONS": f"--require={hook}"}, capture_output=True, text=True, timeout=60)

    def test_a_closeout_killed_around_its_log_line_can_be_run_again(self):
        self.land()
        for source, script in (("before the line", "process.kill(process.pid, 'SIGKILL');"), ("after the line", "write(); process.kill(process.pid, 'SIGKILL');")):
            with self.subTest(source):
                out = self.closed_intent(source)
                self.assertNotIn(self.at_the_log_line(script).returncode, (0, 1))
                if source == "before the line":
                    self.assertIn("Not done: 0", self.change("closeout"))
                self.assertIn("already closed out", self.change("closeout", ok=False))
                self.assertEqual([run for run, *_ in self.friction()].count(out["intent"]), 1)

    def test_a_second_closeout_at_the_same_moment_is_refused(self):
        self.land()
        self.closed_intent()
        # the second closeout runs in full while the first one is about to log; only the first may do so
        first = self.at_the_log_line("""require('node:child_process').execSync('change closeout > "$HOME/second" 2>&1 || true'); write();""")
        self.assertIn("Not done: 0", first.stdout, first.stderr)
        self.assertIn("Another closeout is running", (self.dir / "second").read_text())
        self.assertEqual(len(self.friction()), 1)

    def test_the_friction_is_logged_once_even_if_a_log_helper_outlives_the_closeout(self):
        """A helper that stops its closeout and writes later must not add a second line. The closeout has none: it writes the line itself."""
        self.land()
        out = self.closed_intent()
        shutil.copy2(self.bin / "agent-report", self.bin / "real-report")
        (self.bin / "agent-report").write_text('#!/bin/sh\nmkfifo "$HOME/go" "$HOME/wrote"; kill -9 $PPID; read x < "$HOME/go"; "${0%/*}/real-report" "$@"; echo > "$HOME/wrote"\n')
        subprocess.run(["change", "closeout"], cwd=self.repo, env=self.env, capture_output=True, timeout=60)
        if (self.dir / "go").exists():  # only when a helper was started: finish the closeout first, then let it write
            (self.bin / "real-report").replace(self.bin / "agent-report")
            self.change("closeout")
            shutil.copy2(self.bin / "agent-report", self.bin / "real-report")
            subprocess.run(["sh", "-c", 'echo > "$HOME/go"; read x < "$HOME/wrote"'], env=self.env, timeout=30)
        self.assertEqual(self.friction(), [(out["intent"], "closeout", "cartwmic/scratch: the refund sandbox was down")])

    def test_a_checkout_of_another_repository_is_refused(self):
        self.land()
        self.closed_intent()
        self.git("remote", "set-url", "origin", "git@github.com:cartwmic/other.git")
        self.assertIn("This intent is for cartwmic/scratch and this checkout is cartwmic/other", self.change("closeout", ok=False))
        self.assertEqual(self.friction(), [])
        self.git("remote", "set-url", "origin", "git@github.com:Cartwmic/scratch.git")
        self.assertIn("Not done: 0", self.change("closeout"))

    def test_a_missing_test_and_a_git_failure_are_told_apart(self):
        out = self.closed_intent()
        self.assertIn("git cat-file failed: fatal: invalid object name 'origin/main'", self.change("closeout", ok=False))
        self.assertIn("invalid object name 'origin/main'", self.rows("coordinator/actions.jsonl")[-1]["reason"])
        self.land()
        main = subprocess.run(["git", "rev-parse", "--short", "origin/main"], cwd=self.repo, env=self.env, capture_output=True, text=True, check=True).stdout.strip()
        (self.repo / "later.py").write_text((self.repo / "test_refund.py").read_text())  # passes here, but is not on main
        for test, message in (("later.py::test_text", "path 'later.py' exists on disk, but not in 'origin/main'"),
                              (str(self.repo / "later.py") + "::test_text", "git cat-file failed"),
                              ("refund.test.ts::is planned", f"refund.test.ts::is planned is not proven on origin/main at {main}: missing."),
                              ("refund.test.ts::is skipped", "skipped."), ("refund.test.ts::fails", "failed."), ("own_name.py::test_removed", "missing."),
                              ("refund.test.ts::refund.test.ts", "missing.")):
            out["examples"][1]["test"] = test
            self.save(self.form(), out)
            with self.subTest(test):
                self.assertIn(message, self.change("closeout", ok=False))
                row = self.rows("coordinator/actions.jsonl")[-1]  # the log alone says which request, test and commit, and what happened
                self.assertIn(message, row["reason"])
                self.assertEqual(row["sha256"], out["intent"])
        self.assertEqual(self.friction(), [])
        out["examples"][1]["test"] = "refund.test.ts::shows the refund date"
        self.save(self.form(), out)
        self.assertIn("refund.test.ts::shows the refund date ran and passed on main", self.change("closeout"))
        copies = subprocess.run(["git", "worktree", "list"], cwd=self.repo, env=self.env, capture_output=True, text=True).stdout
        self.assertEqual(len(copies.splitlines()), 1, copies)

    def test_a_pytest_or_go_test_is_never_counted_as_proven(self):
        tests = {"test_pytest.py": "def test_text(): pass\n", "refund_test.go": 'package refund\n\nimport "testing"\n\nfunc TestDate(t *testing.T) {}\n'}
        for name, source in tests.items():
            (self.repo / name).write_text(source)
        self.git("add", *tests)
        self.git("commit", "-qm", "tests in other runners")
        self.land()
        out = self.closed_intent()
        for row, test in zip(out["examples"], ("test_pytest.py::test_text", "refund_test.go::TestDate")):
            row["test"] = test
            self.save(self.form(), out)
            self.assertIn("ay why in not_run", self.change("closeout", ok=False))
            row["not_run"] = "the closeout does not start this runner"
        self.save(self.form(), out)
        report = self.change("closeout")
        self.assertEqual(report.splitlines()[-1], "Not done: 0. Not proven, test not run: 2")
        for example in EXAMPLES:
            self.assertIn("NOT PROVEN, its test was not run: " + example, report)
        self.assertNotIn("ran and passed", report)
        self.assertEqual(self.rows("coordinator/actions.jsonl")[-1]["not_run"], 2)

    def test_a_closeout_that_logs_nothing_stays_open(self):
        out = self.closed_intent()
        out["friction"] = "none"
        self.save(self.form(), out)
        self.land()
        logs = self.state / "agent-harness"
        logs.mkdir()
        for block, message in ((logs / "agent-report.off", "The feedback log is switched off"), (logs / "agent-reports.jsonl", "ENOENT"), (logs / "agent-reports.jsonl", "did not keep the line")):
            block.symlink_to({"ENOENT": self.dir / "missing/log", "did not keep the line": "/dev/null"}.get(message, self.dir / "repo"))
            self.assertIn(message, self.change("closeout", ok=False))
            block.unlink()
        self.assertIn("Not done: 0", self.change("closeout"))
        self.assertEqual(self.friction(), [(out["intent"], "closeout", "cartwmic/scratch: none")])


if __name__ == "__main__":
    unittest.main()
