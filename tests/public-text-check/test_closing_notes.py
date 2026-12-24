"""A note on closing or reopening goes through public-text-check first (personal only), from the refusal to the post.

The rendered shell hook, the real public-text-check and the installed gh wrapper stand in one throwaway home; only the real `gh` is a stand-in.
    python3 tests/public-text-check/test_closing_notes.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import hooks_render  # noqa: E402
import public_text_table  # noqa: E402
GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[0] == "api":
    print("true" if args[1] == "repos/o/hidden" else "false")
elif args[:2] == ["issue", "view"]:
    print(json.dumps({"number": 5, "url": "https://github.com/o/r/issues/5", "closedByPullRequestsReferences": []}))
else:
    open(os.environ["HOME"] + "/posts", "a").write(json.dumps(args) + "\n")
'''
HEADER = "> [!NOTE]\n> \U0001f916 Agent-assisted reply for @octo-login\n\n"
CLOSES = ("gh issue close 5 --repo o/r --reason 'not planned'", "gh issue reopen 5 --repo o/r", "gh pr close 5 --repo o/r --delete-branch", "gh pr reopen 5 --repo o/r")


class ClosingNotes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp(prefix="closing-notes-"))
        cls.addClassCleanup(shutil.rmtree, cls.home, True)
        wrapper, harness = cls.home / ".local/share/gh-wrapper", cls.home / ".local/share/agent-harness"
        for folder in (wrapper / "bin", cls.home / "bin", cls.home / ".config/gh-wrapper"):
            folder.mkdir(parents=True)
        shutil.copytree(hooks_render.hooks_dir("personal"), harness / "hooks")
        shutil.copytree(ROOT / "scripts/gh-wrapper-lib", wrapper / "lib", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "scripts/gh-wrapper", wrapper / "bin/gh")
        shutil.copy(ROOT / "dot_local/bin/executable_public-text-check", cls.home / "bin/public-text-check")
        (cls.home / "bin/gh").write_text(GH)
        for path in (wrapper / "bin/gh", cls.home / "bin/gh", cls.home / "bin/public-text-check"):
            path.chmod(0o755)
        (harness / "public-text-classes.json").write_text(public_text_table.render())
        (cls.home / ".config/gh-wrapper/policy").write_text("on\n")
        (cls.home / "mounted-terms").write_text("zebra-host\n")
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith(("PUBLIC_TEXT_", "XDG_", "AGENT_HARNESS_", "GH_", "LAND_"))}
        cls.env.update(HOME=str(cls.home), PATH="%s:%s:%s" % (wrapper / "bin", cls.home / "bin", os.environ["PATH"]), CLAUDECODE="1",
                       PUBLIC_TEXT_TERMS_FILE=str(cls.home / "mounted-terms"))  # where a machine in container mode has the list

    def setUp(self):
        self.posts = self.home / "posts"
        self.posts.unlink(missing_ok=True)

    def hook(self, command, profile="personal"):
        """The hook's refusal of the command, or None."""
        hooks = self.home / ".local/share/agent-harness/hooks"
        (hooks / "profile").write_text(profile + "\n")
        done = subprocess.run([sys.executable, str(hooks / "refuse_pattern_kill.py")], input=json.dumps({"tool_name": "Bash", "cwd": str(self.home), "tool_input": {"command": command}}),
                              capture_output=True, text=True, env=self.env, cwd=self.home, timeout=60)
        self.assertIn(done.returncode, (0, 2), done.stderr)
        return done.stderr if done.returncode == 2 else None

    def run_it(self, command):
        return subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=self.env, cwd=self.home, timeout=60)

    def note(self, text):
        path = self.home / "note file.aB3xY9"
        path.write_text(text)
        return path

    def test_the_command_in_the_refusal_passes_the_hook_the_check_and_the_wrapper(self):
        for close in CLOSES:
            with self.subTest(close):
                refusal = self.hook(close + " --comment 'It ran on zebra-host'")
                self.assertIn("nothing has checked this text for private details", refusal)
                self.assertIn("F has to start with the agent-written header", refusal)
                self.assertNotIn("zebra", refusal)
                command, = re.findall(r"`(public-text-check [^`]*)`", refusal)
                self.assertEqual(command, "public-text-check --repo o/r --file comment=F && %s --comment \"$(cat F)\"" % close)
                for text, code, posted in ((HEADER + "It ran on zebra-host.\n", 1, 0), ("No header.\n", 1, 0), (HEADER + "Done elsewhere.\n", 0, 1)):
                    filled = re.sub(r"\bF\b", lambda _: "'%s'" % self.note(text), command)
                    self.assertIsNone(self.hook(filled))
                    done = self.run_it(filled)
                    self.assertEqual(done.returncode, code, done.stderr)
                    self.assertEqual(len(self.posts.read_text().splitlines()) if self.posts.exists() else 0, posted, done.stderr)
                self.assertIn(HEADER + "Done elsewhere.", json.loads(self.posts.read_text()))
                self.posts.unlink()

    def test_without_a_note_or_in_a_private_repository_a_close_passes_as_before(self):
        for command in CLOSES + ("gh issue close 5 --repo o/hidden --comment hi", "gh issue close https://github.com/o/hidden/issues/5 -c hi", "gh issue lock 5 --repo o/r", "echo gh issue close 5 -c hi"):
            with self.subTest(command):
                self.assertIsNone(self.hook(command))

    def test_only_the_whole_note_from_the_checked_file_counts(self):
        check = "public-text-check --repo o/r --file comment=/tmp/n && gh issue close 5 --repo o/r "
        for good in ('--comment "$(cat /tmp/n)"', '-c "$(cat /tmp/n)"', '--comment="$(cat /tmp/n)" 2>&1', "-c \"$(cat '/tmp/n')\" --reason completed"):
            with self.subTest(good):
                self.assertIsNone(self.hook(check + good))
        self.assertIsNone(self.hook("public-text-check --repo o/r --file comment=/tmp/n && timeout 60 gh issue close 5 --repo o/r --comment \"$(cat /tmp/n)\""))
        for bad in ('--comment "$(cat /tmp/other)"', '--comment "and $(cat /tmp/n)"', '--comment "$(cat /tmp/n)$(cat /tmp/other)"', '--comment "$(cat /tmp/n /tmp/other)"', '--comment "$(cat)"', '--comment "$()"',
                    '--comment "$(cat /tmp/n; cat /tmp/other)"', '--comment "$(cat "/tmp/n$(date)")"', '--comment "$(head /tmp/n)"', "--comment '$(cat /tmp/n)'", '--comment "$NOTE"', "--comment $(cat /tmp/n)",
                    '--comment "$(cat /tmp/n)" -c"$(cat /tmp/other)"', '-c"$(cat /tmp/other)"', '--comment "$(cat /tmp/n)" -c hi', "--comment"):
            with self.subTest(bad):
                self.assertIn("nothing has checked", self.hook(check + bad) or "")
        for joined in ("%s; %s", "%s || %s", "%s | %s", "! %s && %s"):
            with self.subTest(joined):
                self.assertIn("nothing has checked", self.hook(joined % tuple(check.split(" && ")) + '--comment "$(cat /tmp/n)"') or "")
        self.assertIn("nothing has checked", self.hook(check.replace("o/r", "o/other", 1) + '--comment "$(cat /tmp/n)"') or "")

    def test_a_number_in_a_variable_stays_a_variable_in_the_command_of_the_refusal(self):
        self.assertIn('&& gh issue close $n --repo o/r --comment "$(cat F)"', self.hook("for n in 5 6; do gh issue close $n --repo o/r --comment hi; done") or "")

    def test_a_relative_file_counts_only_in_the_folder_it_was_checked_in(self):
        check, close = "public-text-check --repo o/r --file comment=%s", 'gh issue close 5 --repo o/r --comment "$(cat %s)"'
        for good in (check + " && " + close, "cd /tmp && " + check + " && " + close):
            with self.subTest(good):
                self.assertIsNone(self.hook(good % ("n", "n")))
        self.assertIsNone(self.hook((check + " && cd /tmp && " + close) % ("/tmp/n", "/tmp/n")))
        for step, name in (("cd /tmp", "n"), ("pushd /tmp", "n"), ("cd /tmp", "$F")):
            with self.subTest(step):
                self.assertIn("nothing has checked", self.hook((check + " && " + step + " && " + close) % (name, name)) or "")

    def test_only_steps_that_change_nothing_may_stand_between_the_check_and_the_post(self):
        for post in ('gh issue close 5 --repo o/r --comment "$(cat /tmp/n)"', "gh issue comment 5 --repo o/r --body-file /tmp/n"):
            command = "public-text-check --repo o/r --file comment=/tmp/n && %s && " + post
            for step in ("echo checked", "gh issue view 5 --repo o/r >/dev/null 2>&1", "public-text-check --repo o/r --file comment=/tmp/m", "gh issue comment 4 --repo o/r --body-file /tmp/n 2>&1"):
                with self.subTest(step):
                    self.assertIsNone(self.hook(command % step))
            for step in ("echo more >> /tmp/n", "echo more | tee /tmp/n", "sed -i s/a/b/ /tmp/n", "cp /tmp/m /tmp/n", "F=/tmp/m", "gh issue view 5 --repo o/r > /tmp/n"):
                with self.subTest(step):
                    self.assertIn("nothing has checked", self.hook(command % step) or "")

    def test_the_repository_is_the_one_gh_posts_to(self):
        for command in ("GH_REPO=o/r gh issue reopen 5 -c hi", "GH_REPO=github.com/o/r gh issue comment 5 --body hi"):
            with self.subTest(command):
                self.assertIn("--repo o/r ", self.hook(command) or "")
        self.assertIsNone(self.hook("GH_REPO=o/hidden gh issue reopen 5 -c hi"))
        for setting in ("export GH_REPO=o/r && ", "export GH_REPO=o/r; ", "export GH_REPO=o/r\n", "GH_REPO=o/r; export GH_REPO; "):
            with self.subTest(setting):
                self.assertIn("--repo o/r ", self.hook(setting + "gh issue reopen 5 -c hi") or "")
        self.assertIsNone(self.hook("export GH_REPO=o/hidden && gh issue reopen 5 -c hi"))
        self.assertIn("--repo OWNER/REPO ", self.hook("export GH_REPO=$R && gh issue reopen 5 -c hi") or "")
        with mock.patch.dict(self.env, GH_REPO="o/r"):
            self.assertIn("--repo o/r ", self.hook("gh issue reopen 5 -c hi") or "")

    def test_a_refusal_is_one_row_in_the_guard_log_without_the_note(self):
        log = self.home / ".local/state/agent-harness/guard.jsonl"
        log.unlink(missing_ok=True)
        self.hook("gh pr close 5 --repo o/r --comment 'It ran on zebra-host'")
        row, = (json.loads(line) for line in log.read_text().splitlines())
        self.assertEqual((row["rule"], row["command"]), ("public_comment", "gh pr close"))
        self.assertNotIn("zebra", log.read_text())


if __name__ == "__main__":
    unittest.main()
