"""comment-sync: words from outside never reach its log (dot_local/bin/executable_comment-sync).

The real script runs in this process, once as a child process. `gh` is a stand-in that answers from files the test writes and notes each call;
no network. The other cases are in test_comment_sync.py.

Run directly: python3 tests/comment-sync/test_log_words.py
"""
import json
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402
import old_suite  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_comment_sync import CREATED, FAKE_GH as FAKE_API, SCRIPT, GitHubData, Shartifacts, gh_comment, gh_review  # noqa: E402

_CONTRACT_RAN = False
GONE = "http://127.0.0.1:9/api"  # nothing listens: a shartifacts fetch fails fast
PR = "octo/repo#7"
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write("gh " + " ".join(sys.argv[1:]) + "\\n")
""" + FAKE_API


class Base(GitHubData, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.state = self.dir / "state/comment-sync-state.json"
        self.log = self.dir / "log.jsonl"
        self.calls = self.dir / "calls.txt"
        self.calls.write_text("")
        self.gh_data = self.dir / "gh.json"
        for name, text in (("gh", FAKE_GH),):
            (self.dir / name).write_text(text)
            (self.dir / name).chmod(0o755)
        self.set_gh()
        self.work = self.dir / "work"
        self.work.mkdir()

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "COMMENT_SYNC_STATE_PATH": str(self.state), "COMMENT_SYNC_LOG": str(self.log), "COMMENT_SYNC_GH_BIN": str(self.dir / "gh"),
               "FAKE_GH_DATA": str(self.gh_data), "FAKE_CALLS": str(self.calls)}
        env.update(extra)
        return env

    def run_script(self, *args, stdin=None, cwd=None, **env):
        global _CONTRACT_RAN
        run_env = self.env(**env)
        if old_suite.OLD or not _CONTRACT_RAN:
            _CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=run_env, input=stdin, cwd=cwd or self.work)
        return inproc.run_script(SCRIPT, *args, input=stdin, env=run_env, cwd=cwd or self.work)

    def calls_text(self):
        return self.calls.read_text()

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class PlantedWords(Base):
    """Words planted in everything the command reads never reach its log, and words from GitHub, a page or an argument never reach a saved file either.

    The cases follow the list of read places in the pull request's review record: saved files, fetched comments, arguments, settings and helper output.
    """
    WORDS = "planted words"
    GOOD = {"pr:" + PR: ["issue:1@" + CREATED, "9"], "pending:pr:" + PR: ["issue:2@" + CREATED], "shartifact:other": ["o1"]}

    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Shartifacts)
        self.server.comments = {}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.state.parent.mkdir()

    def env(self, **extra):
        return super().env(**{"COMMENT_SYNC_SHARTIFACTS_URL": "http://127.0.0.1:%d/api" % self.server.server_address[1], **extra})

    def seed(self, state=None):
        self.state.write_text(json.dumps(state or self.GOOD))
        self.log.write_text("")

    def saved(self):
        return json.loads(self.state.read_text())

    def assert_no_words(self):
        for path in (self.log, self.state):
            self.assertNotIn(self.WORDS, path.read_text(), path.name)

    def test_a_saved_state_file(self):
        words = self.WORDS
        for name, bad in (("seen token", {"pr:" + PR: self.GOOD["pr:" + PR] + [words]}),
                          ("pending token", {"pending:pr:" + PR: self.GOOD["pending:pr:" + PR] + ["issue:3@" + words]}),
                          ("nested token", {"pr:" + PR: self.GOOD["pr:" + PR] + [{"id": words}]}),
                          ("page token", {"shartifact:other": ["o1", words]}), ("target", {"pr:" + words: ["issue:3"]}),
                          ("kind", {words + ":x": ["issue:3"]}), ("not a list", {"shartifact:page": words})):
            with self.subTest(name):
                seed = {**self.GOOD, **bad}
                self.seed(state=seed)
                r = self.run_script("ack", "--pr", PR)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn(words, self.log.read_text() + r.stdout + r.stderr)
                state, handled = self.saved(), ("pr:" + PR, "pending:pr:" + PR)
                self.assertLessEqual({"9", "issue:1@" + CREATED, "issue:2@" + CREATED}, set(state["pr:" + PR]))
                self.assertEqual({k: v for k, v in state.items() if k not in handled}, {k: v for k, v in seed.items() if k not in handled}, "every other entry stays as it was")
        for command, bad in ((c, b) for c in ("check", "ack") for b in (words, None)):
            with self.subTest(command, bad=bad):
                self.seed(state={**self.GOOD, "pr:" + PR: bad})
                before = self.saved()
                r = self.run_script(command, "--pr", PR)
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertEqual(self.log_rows()[-1]["error"], "state for pr:%s is not a list" % PR)
                self.assertEqual((self.calls_text(), self.saved()), ("", before), "nothing is read from GitHub and nothing is saved")

    def test_fetched_comments(self):
        words = self.WORDS
        page = {"id": "o1", "author": words, "body": words, "created_at": words}
        for name, gh in (("comment time", dict(issue=[dict(gh_comment(5), updated_at=words)])), ("comment id", dict(issue=[gh_comment(words)])),
                                  ("inline comment time", dict(review=[dict(gh_comment(5), created_at=words)])),
                                  ("review time", dict(reviews=[gh_review(5, "APPROVED", updatedAt=words)])), ("review id", dict(reviews=[gh_review(words, "APPROVED")]))):
            self.set_gh(**gh)
            self.server.comments["/api/page/comments"] = [page]
            for args in (["check", "--pr", PR], ["check", "--shartifact", "page"]):
                with self.subTest(name, args=args):
                    self.seed()
                    r = self.run_script(*args)
                    self.assertIn(r.returncode, (0, 1, 3), r.stderr)
                    self.assertEqual(r.returncode == 3, "--pr" in args, r.stderr)
                    self.assertEqual({k: v for k, v in self.saved().items() if k in self.GOOD}["pr:" + PR], self.GOOD["pr:" + PR])
                    self.assert_no_words()

    def test_arguments_settings_and_helper_output(self):
        words = self.WORDS
        broken = self.dir / words
        broken.write_text("not json")
        for args, env, code in ((["check", "--pr", words], {}, 2), (["ack", "--pr", PR, "--ids", words], {}, 2),
                                (["check", "--shartifact", "page"], {"COMMENT_SYNC_SHARTIFACTS_URL": GONE + "?" + words.replace(" ", "+")}, 4),
                                (["check", "--shartifact", "page"], {"COMMENT_SYNC_SHARTIFACTS_URL": words}, 3),
                                (["check", "--pr", PR], {"COMMENT_SYNC_STATE_PATH": str(broken)}, 3),
                                (["check", "--pr", PR], {"COMMENT_SYNC_GH_BIN": str(self.dir / "no" / words)}, 3), (["check", "--pr", PR], {"FAKE_GH_STDERR": words}, 3)):
            with self.subTest(args=args, env=env):
                self.seed()
                r = self.run_script(*args, **env)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertEqual(len(self.log_rows()), 1)
                self.assertNotIn("planted", self.log.read_text())
                self.assertEqual(self.saved(), self.GOOD)
                self.assert_no_words()

    def test_a_path_or_address_from_a_setting_is_not_logged_even_when_it_looks_like_a_target(self):
        folder = self.dir / "repos/planted/words/issues/1"
        folder.mkdir(parents=True)
        for path in (self.dir / "shartifact:planted-words", folder / "comments"):
            path.write_text("{")
        for setting, value, target in (("STATE_PATH", "shartifact:planted-words", ["--pr", PR]), ("STATE_PATH", "repos/planted/words/issues/1/comments", ["--pr", PR]),
                                       ("SHARTIFACTS_URL", "repos/planted/words/issues", ["--shartifact", "5"])):
            with self.subTest(setting, value=value):
                self.seed()
                r = inproc.run(SCRIPT, "check", *target, cwd=str(self.dir), env=self.env(**{"COMMENT_SYNC_" + setting: value}))
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertIn("planted", r.stderr, "the terminal still names it")
                self.assertIn("(not logged)", self.log_rows()[0]["error"])
                self.assertNotIn("planted", self.log.read_text())

    def test_the_log_check_covers_every_field_that_can_hold_text(self):
        script, words = runpy.run_path(str(SCRIPT)), self.WORDS
        self.addCleanup(os.environ.update, dict(os.environ))
        self.addCleanup(os.environ.clear)  # runs first
        os.environ.update(self.env())
        script["log_record"]({"command": "check", "target": "pr:" + words, "error": script["Unreadable"]("read %s: %s, %d", words, ValueError, 7),
                              "unread_ids": [("pr:" + PR, words), ("pr:" + words, "issue:1"), ("pr:" + PR, "issue:1")]})
        row = self.log_rows()[0]
        self.assertEqual((row["target"], row["error"], row["unread_ids"]),
                         ("pr:(invalid)", "read (not logged): ValueError, 7", ["(not logged)", "(not logged)", "pr:%s:issue:1" % PR]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
