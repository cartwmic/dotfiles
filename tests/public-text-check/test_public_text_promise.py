"""The promise of public-text-check that every pull request is held to (tests/promises.toml): text with a private detail is refused, and nothing passes
when the check cannot run.

It brings its own class table, so a pull request that adds a class to the committed one, or moves it, is not blocked by main's copy of this file.
The committed table is covered by test_public_text_check.py. Every private-looking string is made up.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_public-text-check"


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
                               "--file", "commit=%s" % (self.dir / "text"), *args], capture_output=True, text=True, cwd=self.dir, env={**full, **env})

    def test_a_private_detail_is_refused_and_clean_text_passes(self):
        self.assertEqual(self.check("a clean line\n").returncode, 0)
        for name, text in (("private address", "it listens on 10.0.0.9"), ("owner name", "Pat Example said yes")):
            with self.subTest(name):
                done = self.check(text)
                self.assertEqual(done.returncode, 1, done.stderr)
                for surface in ("title", "body", "commit"):
                    self.assertIn("%s:1: %s" % (surface, name), done.stderr)

    def test_nothing_passes_when_the_check_cannot_run(self):
        broken = self.dir / "broken.json"
        broken.write_text("{")
        for what, env in (("no table", {"PUBLIC_TEXT_CLASSES_FILE": str(self.dir / "missing")}), ("a broken table", {"PUBLIC_TEXT_CLASSES_FILE": str(broken)}),
                          ("unreadable terms", {"PUBLIC_TEXT_TERMS_FILE": str(self.dir)})):
            with self.subTest(what):
                self.assertEqual(self.check("a clean line\n", **env).returncode, 2)

    def test_text_that_cannot_be_read_is_refused(self):
        for what, args in (("a missing file", ("--file", "body=%s" % (self.dir / "missing"))), ("a folder", ("--file", "comment=%s" % self.dir)),
                           ("commits of no repository", ("--commits", "main..HEAD")), ("a pull request with no answer", ("--pr", "7"))):
            with self.subTest(what):
                self.gh('case "$2" in repos/*/pulls/*) exit 1 ;; esac\necho false')
                self.assertEqual(self.check("a clean line\n", *args).returncode, 2)

    def test_a_repository_whose_visibility_is_unknown_is_checked(self):
        for what, does in (("no answer", "exit 1"), ("another answer", "echo maybe")):
            with self.subTest(what):
                self.gh(does)
                self.assertEqual(self.check("it listens on 10.0.0.9").returncode, 1)


if __name__ == "__main__":
    unittest.main()
