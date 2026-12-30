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
        head = self.head()
        out["observations"]["refund"] = dict(kind="use", version=head, action="Sent a text", result="Got the refund")
        out["asked"][0]["words"] = "let me text for a refund"
        for row in out["asked"] + out["lines"] + out["examples"]:
            row["evidence"] = ["refund"]
        for row, name in zip(out["examples"], ("test_text", "test_date")):
            row["test"] = dict(version=head, command=name, result="one passed")
        out["friction"] = "the refund sandbox was down"
        self.save(self.form(), out)
        return out

    def form(self):
        """Outside the checkout, because it holds the owner's words."""
        return self.state / "coordinator/closeouts" / (self.read("intent.json")["sha256"] + ".json")

    def friction(self):
        return [(row["run"], row["stage"], row["message"]) for row in self.rows("agent-harness/agent-reports.jsonl")]

    def test_the_form_says_that_none_is_the_normal_answer_for_friction(self):
        self.intent()
        self.change("intent")
        self.assertIn("For friction, none is the normal answer.", self.change("closeout"))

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
            out["lines"][0].update(evidence=[], not_done="Moved to AGENT-2")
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

    def test_earlier_reports_are_preserved_and_missing_versions_refused(self):
        self.intent()
        self.change("intent")
        self.form().parent.mkdir(parents=True, exist_ok=True)
        self.save(self.form(), {"lines": [{"proof": "earlier report"}]})
        before = self.form().read_bytes()
        other = Path(str(self.form()) + ".new.json")
        self.assertIn(str(other), self.change("brief"))
        self.assertEqual(self.form().read_bytes(), before)
        self.assertEqual(self.read(other)["observations"], {})
        out = self.closed_intent("other-request")
        tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=self.repo, text=True).strip()
        for target, version, reason in ((out["observations"]["refund"], "0" * 40, "git cat-file failed"),
                                        (out["examples"][0]["test"], tree, "Expected commit")):
            with self.subTest(version=version):
                target["version"] = version
                self.save(self.form(), out)
                error = self.change("closeout", ok=False)
                row = self.rows("coordinator/actions.jsonl")[-1]
                self.assertEqual(row["sha256"], out["intent"])
                for detail in (reason, str(self.form()), "other-request", "Reread", version):
                    self.assertIn(detail, error)
                    self.assertIn(detail, row["reason"])
                self.assertEqual(self.friction(), [])
            target["version"] = self.head()

    def test_existing_report_errors_point_back_to_the_form_and_source(self):
        self.intent()
        self.change("intent")
        self.change("brief")
        for content in (self.form().read_text(), "{"):
            self.form().write_text(content)
            error = self.change("closeout", ok=False)
            self.assertIn(str(self.form()), error)
            self.assertIn("owner-1", error)
            self.assertIn("Reread", error)

    def test_review_starts_the_report_and_installation_stays_open(self):
        self.intent()
        self.change("intent")
        self.assertIn(str(self.form()), self.change("brief"))
        out = self.read(self.form())
        head = self.head()
        out["observations"] = {
            "read": dict(kind="instructions", version=head, reader="fresh support agent",
                         materials="full guide and example reply", action="Find when a refund arrives", result="Found the date"),
            "live": dict(kind="installation", version="", action="Reopen the saved date", result=""),
        }
        for row in out["asked"] + out["lines"] + out["examples"]:
            row["evidence"] = ["read", "live"]
        out["asked"][0]["words"] = "Tell me the date"
        for row in out["examples"]:
            row["test"] = dict(command="test_refund", result="two passed", version=head)
        out["friction"] = "none"
        self.save(self.form(), out)
        self.change("brief")
        self.assertEqual(out, self.read(self.form()))
        self.assertIn("installation", self.change("closeout"))
        self.assertEqual([], self.friction())
        out["observations"]["live"]["version"] = head
        out["observations"]["live"]["result"] = "The saved date was still Friday"
        self.save(self.form(), out)
        report = self.change("closeout")
        self.assertEqual(report.count("The saved date was still Friday"), 1)
        self.assertIn("two passed", report)
        self.assertEqual(self.rows("coordinator/actions.jsonl")[-1]["tests"], 2)
        self.assertEqual(report.splitlines()[-2:], ["Not done: 0. Test results reported separately: 2",
            "When the owner has everything they asked for, finish the item: plane-item transition AGENT-1 --state Done --group completed --owner-has '<what the owner now has, checked against their words>'"])
        self.assertIn("full guide and example reply", report)
        self.assertEqual(len(self.friction()), 1)

    def head(self):
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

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
