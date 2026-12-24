"""Black-box test for the examples and closeout parts of dot_local/bin/executable_change. A scratch HOME, state folder and Git repository are used,
with the real change and agent-report commands. The repository is personal, so no owner card and no T3 database are read.

    python3 tests/change-closeout/test_change_closeout.py -v
"""
import contextlib
import hashlib
import json
import os
import shutil
import signal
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
        cls.git(cls, "config", "maintenance.auto", "false")  # after a commit git tidies up in the background, and its lock file comes and goes while setUp copies this folder
        cls.git(cls, "remote", "add", "origin", "https://github.com/cartwmic/scratch.git")
        (cls.repo / "test_refund.py").write_text("def test_text(): ...\ndef test_date(): ...\n")
        (cls.repo / "tests").mkdir()
        (cls.repo / "tests/test_a.py").write_text("")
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

    def test_asking_for_help_prints_the_commands_and_writes_no_file(self):
        for words in (["intent", "--help"], ["intent", "-h"], ["closeout", "--help"], ["settle", "--help"]):
            with self.subTest(words=words):
                help_text = self.change(*words)
                self.assertIn("change intent <file> --ask", help_text)
                self.assertNotIn("[--ask]", help_text)
        self.assertIn("The file comes before the option", self.change("intent", "--ask", ok=False))
        left = subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=30, check=True).stdout
        self.assertEqual(left, "")

    def test_brief_opens_with_the_examples(self):
        self.intent()
        self.change("intent")
        brief = self.change("brief").splitlines()
        self.assertIn("Write a test for each sentence", brief[0])
        self.assertEqual(brief[1:5], [*EXAMPLES, "Owner lines", "1. Refunds by text."])
        asked = [line for line in brief if "'New for you: <one plain sentence of at most 120 characters" in line]
        self.assertEqual((len(asked), "'New for you: nothing new'" in asked[0]), (1, True), brief)

    def test_a_new_intent_needs_examples(self):
        self.intent(examples=None)
        self.assertIn("Add examples to intent.json", self.change("intent", ok=False))

    def test_the_repository_and_the_plane_item_are_written_in_their_one_form(self):
        # gh knows the one repository, by name, by URL and as this checkout
        (self.dir / "kit-bin/gh").write_text('#!/bin/sh\n[ "$1 $2" = "repo view" ] || exit 1\ncase $3 in --json|scratch|https://github.com/cartwmic/scratch) echo cartwmic/scratch ;; *) exit 1 ;; esac\n')
        (self.dir / "kit-bin/gh").chmod(0o755)
        self.intent()
        self.assertNotIn("Filled in", self.change("intent"))
        right = self.read("intent.json")["sha256"]
        for repo, plane in (("", "AGENT-1"), (" ", "Plane: AGENT-1"), ("scratch", "agent-1"), ("https://github.com/cartwmic/scratch", "https://plane.example/personal/browse/AGENT-1/"), ("cartwmic/scratch", "Plane:AGENT-1")):
            with self.subTest(repo=repo, plane=plane):
                self.intent(repo=repo, plane=plane)
                self.assertIn("Filled in: cartwmic/scratch, Plane: AGENT-1\n", self.change("intent"))
                self.assertEqual(self.read("intent.json")["sha256"], right)
        self.intent(repo="nobody-has-this")
        self.assertIn('Put the repository in "repo" in intent.json: GitHub knows no nobody-has-this', self.change("intent", ok=False))
        self.intent(plane="Plane: ")
        self.assertIn("Expected Plane: PROJ-N", self.change("intent", ok=False))

    def test_the_brief_asks_for_the_lines_only_a_person_can_say(self):
        self.intent()
        self.change("intent")
        brief = self.change("brief").splitlines()
        self.assertEqual(brief[-2:], ["Builder: <model>", "Intent: " + self.read("intent.json")["sha256"]])
        self.assertNotIn("Plane: AGENT-1", brief)
        self.assertTrue([line for line in brief if "pr-open adds 'Plane: AGENT-1' from the request" in line], brief)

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
        self.assertEqual(sorted(path.name for path in self.repo.iterdir()), [".git", "intent.json", "test_refund.py", "tests"])
        closed = [row for row in self.rows("coordinator/actions.jsonl") if row["action"] == "change-closeout"]
        self.assertEqual([row["outcome"] for row in closed], ["ok", "ok", "refused"] * 2)
        self.assertEqual(closed[1]["not_done"], 1)

    def test_one_closeout_answers_the_older_requests_it_names(self):
        self.land()
        shas = {}
        for name, plane, day in (("old", "AGENT-1", "2026-12-20"), ("older", "AGENT-1", "2026-12-19"), ("other", "AGENT-2", "2026-12-20"), ("new", "AGENT-1", "2026-12-24")):
            self.intent(source=name, plane="Plane: " + plane)
            self.change("intent")
            shas[name] = self.read("intent.json")["sha256"]
            stored = self.state / "coordinator/intents" / (shas[name] + ".json")  # as --ask stores it
            stored.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.repo / "intent.json", stored)
            path = self.state / "agent-ops/workflows.jsonl"
            path.parent.mkdir(exist_ok=True)
            with path.open("a") as rows:
                rows.write(json.dumps({"utc": day + "T10:00:00.000Z", "key": "land-intent-" + shas[name], "choice": "approve"}) + "\n")
        out = self.closed_intent()
        for covers, why in (([shas["other"]], "is not a request of AGENT-1"), ([shas["new"]], "needs its own closeout"), (["0" * 64], "no stored request"), ("x", "is a list")):
            self.save(self.form(), {**out, "covers": covers})
            self.assertIn(why, self.change("closeout", ok=False))
            self.assertEqual(self.friction(), [], "a refused closeout closes nothing")
        self.save(self.form(), {**out, "covers": [shas["old"], str(self.state / "coordinator/intents" / (shas["older"] + ".json"))]})
        self.assertIn("Covers the older request " + shas["old"], self.change("closeout"))
        self.assertEqual([run for run, *_ in self.friction()], [out["intent"], shas["old"], shas["older"]])

    @contextlib.contextmanager
    def pipe_for(self, log):
        """A pipe in place of this log. Opening one end waits for the other, so a closeout that opens it stands still there."""
        path = self.state / log
        path.parent.mkdir(exist_ok=True)
        kept = path.read_bytes() if path.exists() else None
        path.unlink(missing_ok=True)
        os.mkfifo(path)
        try:
            yield path
        finally:
            path.unlink()
            if kept is not None:
                path.write_bytes(kept)

    def start(self):
        first = subprocess.Popen(["change", "closeout"], cwd=self.repo, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(first.kill)
        return first

    @contextlib.contextmanager
    def before_its_line(self):
        """One closeout that holds the lock and reads the feedback log, which does not end until this block does."""
        def never(*_):
            raise TimeoutError("the closeout never opened the feedback log")
        signal.signal(signal.SIGALRM, never)
        with self.pipe_for("agent-harness/agent-reports.jsonl") as path:
            first = self.start()
            signal.alarm(20)
            end = open(path, "w")
            self.addCleanup(end.close)
            signal.alarm(0)
            yield first
        end.close()

    def kill(self, first):
        first.kill()
        first.communicate(timeout=20)
        self.assertEqual(first.returncode, -signal.SIGKILL)  # it was still running

    def closed_once(self, out):
        self.assertIn("already closed out", self.change("closeout", ok=False))
        self.assertEqual([run for run, *_ in self.friction()].count(out["intent"]), 1)

    def test_a_closeout_killed_before_its_log_line_can_be_run_again(self):
        self.land()
        out = self.closed_intent()
        with self.before_its_line() as first:
            self.kill(first)
        self.assertIn("Not done: 0", self.change("closeout"))
        self.closed_once(out)

    def test_a_closeout_killed_after_its_log_line_is_closed(self):
        self.land()
        out = self.closed_intent()
        with self.pipe_for("coordinator/actions.jsonl"):  # nobody opens the other end, so the closeout cannot end
            first = self.start()
            while not first.stdout.readline().startswith("Not done:"):  # its last words, printed after the line is logged
                self.assertIsNone(first.poll(), "the closeout ended before it logged its line")
            self.assertEqual(len(self.friction()), 1)
            self.kill(first)
        self.closed_once(out)

    def test_a_second_closeout_at_the_same_moment_is_refused(self):
        self.land()
        self.closed_intent()
        with self.before_its_line() as first:
            self.assertIn("Another closeout is running", self.change("closeout", ok=False))
        self.assertIn("Not done: 0", first.communicate(timeout=60)[0])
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

    def test_a_named_test_must_be_on_main_and_no_test_is_reported_as_proven(self):
        out = self.closed_intent()
        self.assertIn("git cat-file failed: fatal: invalid object name 'origin/main'", self.change("closeout", ok=False))
        self.assertIn("test_refund.py::test_text: git cat-file failed: fatal: invalid object name", self.rows("coordinator/actions.jsonl")[-1]["reason"])
        self.land()
        (self.repo / "later.py").write_text("")  # here, but not on main
        for test, message in (("later.py::test_text", "later.py::test_text: git cat-file failed: fatal: path 'later.py' exists on disk, but not in 'origin/main'"), (str(self.repo / "later.py") + "::test_text", "::test_text: git cat-file failed"), ("tests::test_a.py", "tests::test_a.py: git cat-file failed"),
                              ("test_refund.py::test_removed", "test_refund.py::test_removed: that name is not in the file on origin/main")):
            out["examples"][1]["test"] = test
            self.save(self.form(), out)
            self.assertIn(message, self.change("closeout", ok=False))
            row = self.rows("coordinator/actions.jsonl")[-1]  # the log alone says which request and what happened
            self.assertIn(message, row["reason"])
            self.assertEqual(row["sha256"], out["intent"])
        self.assertEqual(self.friction(), [])
        out["examples"][1]["test"] = "test_refund.py::test_date"
        self.save(self.form(), out)
        report = self.change("closeout")
        self.assertIn("Read the reply\n  Test named, not run: test_refund.py::test_date\n  Found at line 2: def test_date(): ...", report)
        self.assertEqual(report.splitlines()[-2:], ["Not done: 0. Tests named, not run: 2",
            "When the owner has everything they asked for, finish the item: plane-item transition AGENT-1 --state Done --group completed --owner-has '<what the owner now has, checked against their words>'"])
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
