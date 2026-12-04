"""comment-sync: the Plane page target, `record`, the watch list and `check-all` (dot_local/bin/executable_comment-sync).

Every test starts the real script as a child process. `gh` and `plane-page` are stand-ins (small Python scripts that answer from files the test writes and note each call);
no network. The older cases are in test_comment_sync.py.

Run directly: python3 tests/comment-sync/test_plane_and_watch.py
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_comment-sync"
PAGE = "6f1c2a9e-0000-4000-8000-000000000001"
PAGE_REF = "WORK:" + PAGE
PR = "octo/repo#7"
SECRET = "please rename the flag, token-looking-text-ghp_NOTREAL"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys, time
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write("gh " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FAKE_GH_SLOW"):
    time.sleep(float(os.environ["FAKE_GH_SLOW"]))
    with open(os.environ["FAKE_CALLS"], "a") as f:
        f.write("gh-finished\\n")
if sys.argv[1:3] == ["pr", "view"]:
    url = os.environ.get("FAKE_GH_PR_URL")
    if not url:
        sys.stderr.write("no pull requests found")
        sys.exit(1)
    print(url)
    sys.exit(0)
data = json.load(open(os.environ["FAKE_GH_DATA"]))
path = sys.argv[-1]
if path in data:
    sys.stdout.write(json.dumps(data[path]))
else:
    sys.stderr.write("404 " + path)
    sys.exit(1)
"""

FAKE_PLANE_PAGE = """#!/usr/bin/env python3
import os, sys
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write("plane-page " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FAKE_PAGE_FAIL"):
    sys.stderr.write("plane-page: Plane refused")
    sys.exit(1)
sys.stdout.write(open(os.environ["FAKE_PAGE"]).read())
"""


def page(updated="2026-12-03T10:00:00Z", body="<p>plan</p>", **more):
    return dict({"id": PAGE, "name": "Plan", "updated_at": updated, "description_html": body}, **more)


def fingerprint(p):
    return "page:%s:%s" % (p["updated_at"], hashlib.sha256(p["description_html"].encode()).hexdigest()[:16])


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
        self.page_file = self.dir / "page.json"
        self.gh_data = self.dir / "gh.json"
        for name, text in (("gh", FAKE_GH), ("plane-page", FAKE_PLANE_PAGE)):
            (self.dir / name).write_text(text)
            (self.dir / name).chmod(0o755)
        self.set_page(page())
        self.set_gh()
        self.work = self.dir / "work"
        self.work.mkdir()

    def set_page(self, p):
        self.page_file.write_text(json.dumps(p))

    def set_gh(self, issue=None, review=None):
        self.gh_data.write_text(json.dumps({"repos/octo/repo/issues/7/comments": issue or [], "repos/octo/repo/pulls/7/comments": review or []}))

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "COMMENT_SYNC_STATE_PATH": str(self.state), "COMMENT_SYNC_WATCHES_PATH": str(self.watches),
               "COMMENT_SYNC_LOG": str(self.log), "COMMENT_SYNC_GH_BIN": str(self.dir / "gh"), "COMMENT_SYNC_PLANE_PAGE_BIN": str(self.dir / "plane-page"),
               "FAKE_GH_DATA": str(self.gh_data), "FAKE_PAGE": str(self.page_file), "FAKE_CALLS": str(self.calls)}
        env.update(extra)
        return env

    def run_script(self, *args, stdin=None, cwd=None, **env):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=self.env(**env), input=stdin, cwd=cwd or self.work)

    def calls_text(self):
        return self.calls.read_text()

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def git_repo(self, branch):
        repo = self.dir / "repo"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", branch, str(repo)], check=True)
        return repo


class PlanePage(Base):
    def test_a_page_never_recorded_is_unread(self):
        r = self.run_script("check", "--plane-page", PAGE_REF)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("plane-page:" + PAGE, r.stdout)
        self.assertIn("edited since you last wrote it", r.stdout)
        self.assertIn("get --project WORK %s --json" % PAGE, self.calls_text())

    def test_record_from_the_write_response_then_check_is_clean(self):
        written = page()
        r = self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(written))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state.read_text()), {"plane-page:" + PAGE: [fingerprint(written)]})
        self.assertEqual(self.run_script("check", "--plane-page", PAGE_REF).returncode, 0)

    def test_an_edit_after_the_agents_write_is_unread_until_acked(self):
        self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(page()))
        self.set_page(page(updated="2026-12-03T11:00:00Z", body="<p>owner changed it</p>"))
        edited = self.run_script("check", "--plane-page", PAGE_REF)
        self.assertEqual(edited.returncode, 1, edited.stdout)
        self.assertNotIn("owner changed it", edited.stdout, "the page text is never echoed")
        self.assertEqual(self.run_script("ack", "--plane-page", PAGE_REF).returncode, 0)
        self.assertEqual(self.run_script("check", "--plane-page", PAGE_REF).returncode, 0)

    def test_same_time_but_a_different_body_is_unread(self):
        self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(page()))
        self.set_page(page(body="<p>other text</p>"))
        self.assertEqual(self.run_script("check", "--plane-page", PAGE_REF).returncode, 1)

    def test_the_project_may_be_spelled_three_ways_and_the_state_is_one(self):
        self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(page()))
        for project in ("WORK", "3f2a1c9e-1111-4222-8333-444455556666", "work"):
            self.assertEqual(self.run_script("check", "--plane-page", "%s:%s" % (project, PAGE)).returncode, 0, project)
        self.assertEqual({k.replace("pending:", "") for k in json.loads(self.state.read_text())}, {"plane-page:" + PAGE})

    def test_record_without_page_json_reads_the_page_now(self):
        self.assertEqual(self.run_script("record", "--plane-page", PAGE_REF).returncode, 0)
        self.assertEqual(self.run_script("check", "--plane-page", PAGE_REF).returncode, 0)

    def test_plane_page_failing_is_exit_3_and_saves_nothing(self):
        r = self.run_script("check", "--plane-page", PAGE_REF, FAKE_PAGE_FAIL="1")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.run_script("record", "--plane-page", PAGE_REF, FAKE_PAGE_FAIL="1").returncode, 3)

    def test_an_answer_with_no_updated_at_is_exit_3(self):
        self.page_file.write_text(json.dumps({"id": PAGE, "description_html": "<p>x</p>"}))
        self.assertEqual(self.run_script("check", "--plane-page", PAGE_REF).returncode, 3)

    def test_record_with_unreadable_json_is_exit_3(self):
        r = self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin="not json")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)

    def test_bad_refs_are_exit_2_and_never_reach_plane_page(self):
        for ref in ("WORK", "WORK:../x", "..:" + PAGE, "a b:" + PAGE, ":" + PAGE):
            r = self.run_script("check", "--plane-page", ref)
            self.assertEqual(r.returncode, 2, ref + r.stdout + r.stderr)
        self.assertEqual(self.calls_text(), "")

    def test_old_fingerprints_are_capped(self):
        for i in range(60):
            self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(page(updated="2026-12-03T10:%02d:%02dZ" % (i // 60, i % 60))))
        kept = json.loads(self.state.read_text())["plane-page:" + PAGE]
        self.assertEqual(len(kept), 50)
        self.assertIn("2026-12-03T10:00:59Z", kept[-1])

    def test_ack_with_many_ids_keeps_the_newest_50(self):
        ids = ",".join("page:2026-12-03T10:%02d:%02dZ:x" % (i // 60, i % 60) for i in range(60))
        self.assertEqual(self.run_script("ack", "--plane-page", PAGE_REF, "--ids", ids).returncode, 0)
        kept = json.loads(self.state.read_text())["plane-page:" + PAGE]
        self.assertEqual(len(kept), 50)
        self.assertIn("10:00:59Z", kept[-1])

    def test_log_rows_hold_counts_and_never_page_text(self):
        self.set_page(page(body="<p>%s</p>" % SECRET))
        self.run_script("check", "--plane-page", PAGE_REF)
        self.assertNotIn(SECRET, self.log.read_text())
        self.assertEqual(self.log_rows()[-1]["target"], "plane-page:" + PAGE)


class Watches(Base):
    def test_ack_alone_registers_the_target(self):
        self.run_script("ack", "--pr", PR, "--ids", "issue:1")
        self.assertIn("pr:" + PR, self.watches.read_text())

    def test_the_plane_page_binary_is_found_on_PATH_when_none_sits_beside_the_script(self):
        lone = self.dir / "lone"
        lone.mkdir()
        (lone / "comment-sync").write_text(SCRIPT.read_text())
        env = self.env(PATH=str(self.dir) + os.pathsep + os.environ["PATH"])
        env.pop("COMMENT_SYNC_PLANE_PAGE_BIN")
        done = subprocess.run([sys.executable, "-I", str(lone / "comment-sync"), "check", "--plane-page", PAGE_REF], capture_output=True, text=True, timeout=60, env=env, cwd=self.work)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("get --project WORK %s --json" % PAGE, self.calls_text(), "the stand-in on PATH answered")

    def test_check_ack_and_record_register_the_target_for_the_toplevel(self):
        repo = self.git_repo("feat")
        self.set_gh(issue=[{"id": 1, "user": {"login": "o"}, "created_at": "x", "body": SECRET}])
        self.run_script("check", "--pr", PR, cwd=repo)
        self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(page()), cwd=repo)
        data = json.loads(self.watches.read_text())
        self.assertEqual(list(data), [str(repo.resolve())])
        self.assertEqual(sorted(data[str(repo.resolve())]["targets"]), ["plane-page:" + PAGE, "pr:" + PR])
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
        self.run_script("watch", "--plane-page", PAGE_REF)
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pr:" + PR, r.stdout)
        self.assertIn("look at line 4", r.stdout)
        self.assertIn("plane-page:" + PAGE, r.stdout)

    def test_clean_targets_print_nothing(self):
        self.run_script("watch", "--pr", PR)
        r = self.run_script("check-all", "--cwd", str(self.work))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_a_target_that_cannot_be_read_is_named_never_dropped(self):
        self.run_script("watch", "--plane-page", PAGE_REF)
        r = self.run_script("check-all", "--cwd", str(self.work), FAKE_PAGE_FAIL="1")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("comment-sync could not check plane-page:%s" % PAGE, r.stdout)

    def test_unread_beats_a_failure_in_the_exit_code_and_both_are_printed(self):
        self.set_gh(issue=[{"id": 1, "user": {"login": "owner"}, "created_at": "t", "body": "read me"}])
        self.run_script("watch", "--pr", PR)
        self.run_script("watch", "--plane-page", PAGE_REF)
        r = self.run_script("check-all", "--cwd", str(self.work), FAKE_PAGE_FAIL="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("read me", r.stdout)
        self.assertIn("could not check plane-page", r.stdout)

    def test_a_slow_target_times_out_with_a_visible_notice_inside_the_budget(self):
        self.run_script("watch", "--pr", PR)
        started = time.monotonic()
        r = self.run_script("check-all", "--cwd", str(self.work), "--timeout", "1", FAKE_GH_SLOW="5")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("could not check pr:%s: no answer within 1.0 seconds" % PR, r.stdout)

    def test_a_slow_gh_child_is_killed_at_the_budget_not_left_running(self):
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
