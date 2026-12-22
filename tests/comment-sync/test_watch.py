"""comment-sync: the watch list, `check-all` and the dropping of retired `plane-page` entries (dot_local/bin/executable_comment-sync).

Every test starts the real script as a child process. `gh` is a stand-in (a small Python script that answers from files the test writes and notes each call);
no network. The older cases are in test_comment_sync.py.

Run directly: python3 tests/comment-sync/test_watch.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402
import old_suite  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_comment_sync import FAKE_GH as FAKE_API, gh_review  # noqa: E402

SCRIPT = ROOT / "dot_local/bin/executable_comment-sync"
_WATCH_CONTRACT_RAN = False
PAGE = "6f1c2a9e-0000-4000-8000-000000000001"
GONE = "http://127.0.0.1:9/api"  # nothing listens: a shartifacts fetch fails fast
PR = "octo/repo#7"
SECRET = "please rename the flag, token-looking-text-ghp_NOTREAL"

FAKE_GH_SLOW_BLOCK = """if os.environ.get("FAKE_GH_SLOW"):
    import time
    time.sleep(float(os.environ["FAKE_GH_SLOW"]))
    with open(os.environ["FAKE_CALLS"], "a") as f:
        f.write("gh-finished\\n")
"""

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write("gh " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["pr", "view"]:
    url = os.environ.get("FAKE_GH_PR_URL")
    if not url:
        sys.stderr.write("no pull requests found")
        sys.exit(1)
    print(url)
    sys.exit(0)
""" + FAKE_API

FAKE_GH_SLOW = FAKE_GH.replace('if sys.argv[1:3] == ["pr", "view"]:', FAKE_GH_SLOW_BLOCK + 'if sys.argv[1:3] == ["pr", "view"]:', 1)

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.state = self.dir / "state/comment-sync-state.json"
        self.watches = self.dir / "state/comment-sync-watches.json"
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

    def set_gh(self, issue=None, review=None, reviews=None):
        self.gh_data.write_text(json.dumps({
            "repos/octo/repo/issues/7/comments": issue or [],
            "repos/octo/repo/pulls/7/comments": review or [],
            "reviews": reviews or [],
        }))

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "COMMENT_SYNC_STATE_PATH": str(self.state), "COMMENT_SYNC_WATCHES_PATH": str(self.watches),
               "COMMENT_SYNC_LOG": str(self.log), "COMMENT_SYNC_GH_BIN": str(self.dir / "gh"),
               "FAKE_GH_DATA": str(self.gh_data), "FAKE_CALLS": str(self.calls)}
        env.update(extra)
        return env

    def run_script(self, *args, stdin=None, cwd=None, **env):
        global _WATCH_CONTRACT_RAN
        run_env = self.env(**env)
        if old_suite.OLD or not _WATCH_CONTRACT_RAN or (args and args[0] == "check-all"):
            _WATCH_CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=run_env, input=stdin, cwd=cwd or self.work)
        return inproc.run_script(SCRIPT, *args, input=stdin, env=run_env, cwd=cwd or self.work)

    def calls_text(self):
        return self.calls.read_text()

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def git_repo(self, branch):
        repo = self.dir / "repo"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", branch, str(repo)], check=True)
        return repo


class RetiredPlanePages(Base):
    """Plane Pages are retired. A `plane-page` entry left in either state file is skipped and dropped, never a crash."""

    def seed_watches(self, root):
        self.watches.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        self.watches.write_text(json.dumps({str(root): {"targets": {
            "plane-page:" + PAGE: {"kind": "plane-page", "ref": "WORK:" + PAGE, "at": now},
            "pr:" + PR: {"kind": "pr", "ref": PR, "at": now}}}}))

    def test_a_stale_watch_entry_is_skipped_dropped_and_logged_once(self):
        self.seed_watches(self.work.resolve())
        self.set_gh(issue=[{"id": 1, "user": {"login": "owner"}, "created_at": "t", "body": "still read"}])
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("still read", r.stdout)
        self.assertNotIn("plane-page", r.stdout + r.stderr)
        self.assertEqual(sorted(json.loads(self.watches.read_text())[str(self.work.resolve())]["targets"]), ["pr:" + PR])
        stale_rows = [row for row in self.log_rows() if row["outcome"] == "dropped-stale"]
        self.assertEqual(len(stale_rows), 1)
        self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(len([row for row in self.log_rows() if row["outcome"] == "dropped-stale"]), 1, "dropped once, not logged again")

    def test_a_stale_state_key_is_dropped_and_a_live_key_kept(self):
        self.seed_watches(self.work.resolve())
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"plane-page:" + PAGE: ["page:x:y"], "pending:plane-page:" + PAGE: ["page:x:y"], "pr:" + PR: ["issue:1"]}))
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1"]})

    def test_a_state_file_holding_only_stale_keys_does_not_crash_check_all(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"plane-page:" + PAGE: ["page:x:y"]}))
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_the_flag_and_the_record_command_no_longer_exist(self):
        for args in (("check", "--plane-page", "WORK:" + PAGE), ("watch", "--plane-page", "WORK:" + PAGE), ("record", "--plane-page", "WORK:" + PAGE)):
            r = self.run_script(*args)
            self.assertEqual(r.returncode, 2, args)
        self.assertEqual(self.calls_text(), "")


class Watches(Base):
    def test_check_all_does_not_log_a_folder_that_does_not_exist(self):
        self.run_script("check-all", "--cwd", str(self.work / "private note"))
        self.assertEqual(self.log_rows()[-1]["target"], "check-all:(no such folder)")
        self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(self.log_rows()[-1]["target"], "check-all:%s" % self.work)
        self.assertNotIn("private note", self.log.read_text())

    def test_ack_alone_registers_the_target(self):
        self.run_script("ack", "--pr", PR, "--ids", "issue:1")
        self.assertIn("pr:" + PR, self.watches.read_text())

    def test_check_and_ack_register_the_target_for_the_toplevel(self):
        repo = self.git_repo("feat")
        self.set_gh(issue=[{"id": 1, "user": {"login": "o"}, "created_at": "x", "body": SECRET}])
        self.run_script("check", "--pr", PR, cwd=repo)
        self.run_script("ack", "--shartifact", PAGE, "--ids", "c1", cwd=repo)
        data = json.loads(self.watches.read_text())
        self.assertEqual(list(data), [str(repo.resolve())])
        self.assertEqual(sorted(data[str(repo.resolve())]["targets"]), ["pr:" + PR, "shartifact:" + PAGE])
        self.assertNotIn(SECRET, self.watches.read_text())

    def test_watch_registers_without_fetching(self):
        r = self.run_script("watch", "--shartifact", "abc_1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls_text(), "")
        self.assertIn("shartifact:abc_1", self.watches.read_text())

    def test_a_target_not_seen_for_14_days_is_dropped(self):
        self.run_script("watch", "--pr", PR)
        data = json.loads(self.watches.read_text())
        root = next(iter(data))
        data[root]["targets"]["pr:" + PR]["at"] = int(time.time()) - 15 * 86400
        self.watches.write_text(json.dumps(data))
        self.run_script("watch", "--shartifact", "fresh")
        self.assertEqual(sorted(json.loads(self.watches.read_text())[root]["targets"]), ["shartifact:fresh"])

    def test_a_broken_watches_file_fails_watch_but_not_the_check(self):
        self.watches.parent.mkdir(parents=True)
        self.watches.write_text("{not json")
        self.assertEqual(self.run_script("watch", "--pr", PR).returncode, 3)
        self.set_gh(issue=[{"id": 1, "user": {"login": "o"}, "created_at": "x", "body": "hi"}])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1, "a bad watches file never changes what check answers")


class CheckAll(Base):
    def test_nothing_watched_and_no_branch_pull_request_is_silent_and_makes_no_call(self):
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(self.calls_text(), "")

    def test_lists_unread_on_every_watched_target(self):
        self.set_gh(issue=[{"id": 1, "user": {"login": "owner"}, "created_at": "t", "body": "look at line 4"}])
        self.run_script("watch", "--pr", PR)
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pr:" + PR, r.stdout)
        self.assertIn("look at line 4", r.stdout)

    def test_clean_targets_print_nothing(self):
        self.run_script("watch", "--pr", PR)
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_check_all_saves_and_logs_the_review_revision_never_the_text(self):
        self.set_gh(reviews=[gh_review(9, "APPROVED", body=SECRET, updatedAt="t")])
        self.run_script("watch", "--pr", PR)
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("APPROVED", r.stdout)
        self.assertIn("gh api graphql", self.calls_text())
        self.assertEqual(json.loads(self.state.read_text()), {"pending:pr:" + PR: ["reviewsum:9@t"]})
        self.assertEqual(self.log_rows()[-1]["unread_ids"], ["pr:" + PR + ":reviewsum:9@t"])
        self.assertNotIn(SECRET, self.log.read_text())

    def test_a_target_that_cannot_be_read_is_named_never_dropped(self):
        self.run_script("watch", "--shartifact", PAGE)
        r = self.run_script("check-all", "--cwd", str(self.work), COMMENT_SYNC_SHARTIFACTS_URL=GONE)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("comment-sync could not check shartifact:%s" % PAGE, r.stdout)

    def test_unread_beats_a_failure_in_the_exit_code_and_both_are_printed(self):
        self.set_gh(issue=[{"id": 1, "user": {"login": "owner"}, "created_at": "t", "body": "read me"}])
        self.run_script("watch", "--pr", PR)
        self.run_script("watch", "--shartifact", PAGE)
        r = self.run_script("check-all", "--cwd", str(self.work), COMMENT_SYNC_SHARTIFACTS_URL=GONE)
        self.assertEqual(r.returncode, 1)
        self.assertIn("read me", r.stdout)
        self.assertIn("could not check shartifact", r.stdout)

    def test_a_slow_target_times_out_with_a_visible_notice_inside_the_budget(self):
        (self.dir / "gh").write_text(FAKE_GH_SLOW)
        self.run_script("watch", "--pr", PR)
        started = time.monotonic()
        r = self.run_script("check-all", "--cwd", str(self.work), "--timeout", "1", FAKE_GH_SLOW="5")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("could not check pr:%s: no answer within 1.0 seconds" % PR, r.stdout)

    def test_a_slow_gh_child_is_killed_at_the_budget_not_left_running(self):
        (self.dir / "gh").write_text(FAKE_GH_SLOW)
        self.run_script("watch", "--pr", PR)
        self.run_script("check-all", "--cwd", str(self.work), "--timeout", "1", FAKE_GH_SLOW="3")
        time.sleep(3.5)  # past the stand-in's own sleep: a child left running would have written its finish line by now
        self.assertNotIn("gh-finished", self.calls_text())

    def test_only_five_targets_are_checked_newest_first(self):
        for i in range(7):
            self.run_script("watch", "--shartifact", "page%d" % i)
            time.sleep(0.01)
        data = json.loads(self.watches.read_text())
        root = next(iter(data))
        for i in range(7):
            data[root]["targets"]["shartifact:page%d" % i]["at"] = int(time.time()) - 100 + i
        self.watches.write_text(json.dumps(data))
        r = self.run_script("check-all", "--cwd", str(self.work), COMMENT_SYNC_SHARTIFACTS_URL="http://127.0.0.1:9/api")
        self.assertEqual(r.stdout.count("could not check"), 5, r.stdout)
        self.assertNotIn("page0", r.stdout)
        self.assertIn("page6", r.stdout)

    def test_a_branch_pull_request_is_found_without_being_registered_first(self):
        repo = self.git_repo("feat/x")
        self.set_gh(issue=[{"id": 9, "user": {"login": "owner"}, "created_at": "t", "body": "new on a fresh PR"}])
        r = self.run_script("check-all", "--cwd", str(repo), FAKE_GH_PR_URL="https://github.com/octo/repo/pull/7")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("new on a fresh PR", r.stdout)
        self.assertIn("pr:" + PR, self.watches.read_text(), "the found pull request stays watched")

    def test_a_branch_with_no_pull_request_is_not_asked_again_for_5_minutes(self):
        repo = self.git_repo("feat/y")
        self.assertEqual(self.run_script("check-all", "--cwd", str(repo)).returncode, 0)
        self.assertEqual(self.run_script("check-all", "--cwd", str(repo)).returncode, 0)
        self.assertEqual(self.calls_text().count("pr view"), 1)

    def test_a_default_branch_is_not_asked(self):
        repo = self.git_repo("main")
        self.run_script("check-all", "--cwd", str(repo), FAKE_GH_PR_URL="https://github.com/octo/repo/pull/7")
        self.assertEqual(self.calls_text(), "")

    def test_each_worktree_keeps_its_own_targets(self):
        a, b = self.dir / "a", self.dir / "b"
        for d in (a, b):
            d.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(d)], check=True)
        self.set_gh(issue=[{"id": 1, "user": {"login": "o"}, "created_at": "t", "body": "x"}])
        self.run_script("watch", "--pr", PR, cwd=a)
        self.assertEqual(self.run_script("check-all", "--cwd", str(b)).stdout, "")
        self.assertEqual(self.run_script("check-all", "--cwd", str(a)).returncode, 1)

    def test_a_run_is_logged_with_counts_and_no_text(self):
        self.set_gh(issue=[{"id": 1, "user": {"login": "o"}, "created_at": "t", "body": SECRET}])
        self.run_script("watch", "--pr", PR)
        self.run_script("check-all", "--cwd", str(self.work))
        row = self.log_rows()[-1]
        self.assertEqual((row["command"], row["outcome"], row["unread"]), ("check-all", "unread", 1))
        self.assertNotIn(SECRET, self.log.read_text())


    def test_bot_and_agent_marked_pr_comments_are_ignored(self):
        self.set_gh(issue=[
            {"id": 1, "user": {"login": "dependabot[bot]", "type": "Bot"}, "created_at": "t", "body": "bump"},
            {"id": 2, "user": {"login": "cartwmic", "type": "User"}, "created_at": "t", "body": "Review PASS\n<!-- agent-comment -->"},
        ])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_main_turn_does_not_poison_pr_branch_discovery(self):
        repo = self.dir / "repo-switch"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        self.set_gh(issue=[{"id": 9, "user": {"login": "o"}, "created_at": "t", "body": "owner note"}])
        self.assertEqual(self.run_script("check-all", "--cwd", str(repo)).returncode, 0)
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feat/pr-7"], check=True)
        res = self.run_script("check-all", "--cwd", str(repo), FAKE_GH_PR_URL="https://github.com/octo/repo/pull/7")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("owner note", res.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
