"""The promise of public-text-check that every pull request is held to (tests/promises.toml): text with a private detail is refused, and nothing passes
when the check cannot run.

It brings its own class table, so a pull request that adds a class to the committed one, or moves it, is not blocked by main's copy of this file.
The committed table is covered by test_public_text_check.py. Every private-looking string is made up.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_public-text-check"
DETAILS = (("private address", "it listens on 10.0.0.9"), ("owner name", "Pat Example said yes"))


class PublicTextPromise(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.gh("echo false")  # the repository is public
        self.table = self.dir / "classes.json"
        self.table.write_text(json.dumps({"classes": [{"name": "private address", "pattern": r"\b10\.0\.0\.\d+"}]}))
        self.terms = self.dir / "terms"
        self.terms.write_text("owner name\tPat Example\n")

    def gh(self, does):
        (self.dir / "gh").write_text("#!/bin/sh\n%s\n" % does)
        (self.dir / "gh").chmod(0o755)

    def check(self, text, *args, **env):
        (self.dir / "text").write_text(text)
        full = dict(os.environ, PATH="%s:%s" % (self.dir, os.environ["PATH"]), XDG_STATE_HOME=str(self.dir / "state"),
                    PUBLIC_TEXT_CLASSES_FILE=str(self.table), PUBLIC_TEXT_TERMS_FILE=str(self.terms))
        full.pop("PUBLIC_TEXT_SKIP", None)
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", "someone/public", "--title", text, "--file", "body=%s" % (self.dir / "text"),
                               "--file", "comment=%s" % (self.dir / "text"), "--file", "commit=%s" % (self.dir / "text"), *args], capture_output=True, text=True, cwd=self.dir, env={**full, **env})

    def test_a_private_detail_is_refused_and_clean_text_passes(self):
        self.assertEqual(self.check("a clean line\n").returncode, 0)
        for name, text in DETAILS:
            with self.subTest(name):
                done = self.check(text)
                self.assertEqual(done.returncode, 1, done.stderr)
                for surface in ("title", "body", "comment", "commit"):
                    self.assertIn("%s:1: %s" % (surface, name), done.stderr)

    def test_nothing_passes_when_the_check_cannot_run(self):
        broken = self.dir / "broken.json"
        broken.write_text("{")
        for what, env in (("no table", {"PUBLIC_TEXT_CLASSES_FILE": str(self.dir / "missing")}), ("a broken table", {"PUBLIC_TEXT_CLASSES_FILE": str(broken)}),
                          ("unreadable terms", {"PUBLIC_TEXT_TERMS_FILE": str(self.dir)})):
            with self.subTest(what):
                self.assertEqual(self.check("a clean line\n", **env).returncode, 2)

    def test_text_that_cannot_be_read_is_refused(self):
        no_pull = 'case "$*" in */pulls/*) exit 1 ;; esac\necho false'
        no_commits = 'case "$*" in */commits*) exit 1 ;; */pulls/*) echo "{}" ;; *) echo false ;; esac'
        for what, gh, args in (("a missing file", no_pull, ("--file", "body=%s" % (self.dir / "missing"))), ("a folder", no_pull, ("--file", "comment=%s" % self.dir)),
                               ("commits of no repository", no_pull, ("--commits", "main..HEAD")), ("a pull request with no answer", no_pull, ("--pr", "7")),
                               ("a pull request whose commits give no answer", no_commits, ("--pr", "7"))):
            with self.subTest(what):
                self.gh(gh)
                self.assertEqual(self.check("a clean line\n", *args).returncode, 2)

    def pull_request(self, title="a title", body="a body", first="first", second="second", last="last"):
        """GitHub's answers for one with three commits, oldest first, on two pages; without --paginate it gives the first page only."""
        pages = [[{"sha": sha * 8, "commit": {"message": message}} for sha, message in page] for page in ((("a", first), ("b", second)), (("c", last),))]
        for name, answer in (("pull", {"title": title, "body": body}), ("pages", pages), ("page", pages[0])):
            (self.dir / name).write_text(json.dumps(answer))
        self.gh('case "$*" in\n  */commits*) case "$*" in *--paginate*) cat pages ;; *) cat page ;; esac ;;\n  */pulls/*) cat pull ;;\n  *) echo false ;;\nesac')

    def test_a_private_detail_anywhere_in_a_pull_request_is_refused(self):
        self.pull_request()
        done = self.check("a clean line\n", "--pr", "7")
        self.assertEqual(done.returncode, 0, done.stderr)
        for where, label in (("title", "title"), ("body", "body"), ("first", "commit aaaaaaaa"), ("second", "commit bbbbbbbb"), ("last", "commit cccccccc")):
            for name, text in DETAILS:
                for line, before in ((1, ""), (3, "a subject\n\n"))[:1 if where == "title" else 2]:
                    with self.subTest(where, name=name, line=line):
                        self.pull_request(**{where: before + text})
                        done = self.check("a clean line\n", "--pr", "7")
                        self.assertEqual(done.returncode, 1, done.stderr)
                        self.assertIn("%s:%d: %s" % (label, line, name), done.stderr)

    def test_a_private_detail_in_any_commit_of_a_range_is_refused(self):
        def git(*args):
            return subprocess.run(["git", "-C", str(self.dir), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        (address, on), (owner, yes) = DETAILS
        for message in ("start", on, "clean", "a subject\n\n" + yes, yes, "clean", "a subject\n\n" + on, "clean again"):
            git("commit", "-q", "--allow-empty", "-m", message)
        for commits, private in (("HEAD~7..HEAD", {"HEAD~6": "1: " + address, "HEAD~4": "3: " + owner, "HEAD~3": "1: " + owner, "HEAD~1": "3: " + address}),
                                 ("HEAD~2..HEAD~1", {"HEAD~1": "3: " + address}), ("HEAD~1..HEAD", {})):
            with self.subTest(commits):
                done = self.check("a clean line\n", "--commits", commits)
                self.assertEqual(done.returncode, 1 if private else 0, done.stderr)
                self.assertCountEqual(re.findall(r"commit (\w+:\d+: (?:%s|%s))" % (address, owner), done.stderr),
                                      ["%s:%s" % (git("rev-parse", commit)[:8], hit) for commit, hit in private.items()])

    def test_a_repository_whose_visibility_is_unknown_is_checked(self):
        for what, does in (("no answer", "exit 1"), ("another answer", "echo maybe")):
            with self.subTest(what):
                self.gh(does)
                self.assertEqual(self.check("a clean line\n").returncode, 0)
                done = self.check("it listens on 10.0.0.9")
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("title:1: private address", done.stderr)  # a crash exits 1 too


if __name__ == "__main__":
    unittest.main()
