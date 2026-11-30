"""scripts/ci-reuse.py: a push to main skips the suite only when a pull_request run passed the whole suite on the same tree (dotfiles issue 1116).

Each test runs the real script against a fake `gh api` that answers from a fixture. The promise: a tree no full run vouched for is always run; every doubt runs the suite.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci-reuse.py"
REPO = "owner/repo"
TREE = "a" * 40
PATH = ".github/workflows/ci.yml"

GH = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    fixture = json.load(open(os.environ["FAKE_GH_FIXTURE"]))
    assert sys.argv[1] == "api", sys.argv
    path = sys.argv[2]
    for needle, answer in fixture.items():
        if needle in path:
            if isinstance(answer, str):
                print(answer, file=sys.stderr); sys.exit(1)
            print(json.dumps(answer)); sys.exit(0)
    print("fake gh: unhandled " + path, file=sys.stderr); sys.exit(1)
''')


def artifact(aid, run_id, tree=TREE, expired=False):
    return {"id": aid, "name": f"tested-tree-{tree}", "expired": expired, "workflow_run": {"id": run_id}}


def run_row(event="pull_request", conclusion="success", status="completed", path=PATH, fork=False):
    return {"event": event, "conclusion": conclusion, "status": status, "path": path,
            "repository": {"id": 1}, "head_repository": {"id": 2 if fork else 1}}


def jobs(tests="success", mise="success"):
    return {"jobs": [{"name": "tests", "conclusion": tests}, {"name": "mise-tests", "conclusion": mise}, {"name": "release-pins", "conclusion": "success"}]}


class CiReuse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "bin").mkdir()
        gh = t / "bin" / "gh"
        gh.write_text(GH)
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.fixture = t / "fixture.json"
        self.out = t / "github-output"
        self.env = {**os.environ, "PATH": f"{t / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(self.fixture)}

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, **fixture):
        self.fixture.write_text(json.dumps(fixture))
        self.out.unlink(missing_ok=True)
        r = subprocess.run([sys.executable, str(SCRIPT), "--repo", REPO, "--tree", TREE, "--github-output", str(self.out)],
                           capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)   # never a failure: a doubt runs the suite, it does not break the run
        return r.stdout, self.out.read_text().strip()

    def passed(self, **over):
        return {f"artifacts?name=tested-tree-{TREE}": {"artifacts": [artifact(10, 77)]},
                "actions/runs/77/jobs": jobs(**{k: v for k, v in over.items() if k in ("tests", "mise")}),
                "actions/runs/77": run_row(**{k: v for k, v in over.items() if k not in ("tests", "mise")})}

    def test_a_pull_request_run_that_passed_both_jobs_on_the_tree_is_reused(self):
        out, written = self.ask(**self.passed())
        self.assertEqual(written, "run=77")
        self.assertIn("reuse 77", out)

    def test_no_run_recorded_the_tree_runs_the_suite(self):
        out, written = self.ask(**{f"artifacts?name=tested-tree-{TREE}": {"artifacts": []}})
        self.assertEqual(written, "run=")
        self.assertIn("run the suite", out)

    def test_an_expired_record_runs_the_suite(self):
        fx = self.passed()
        fx[f"artifacts?name=tested-tree-{TREE}"] = {"artifacts": [artifact(10, 77, expired=True)]}
        self.assertEqual(self.ask(**fx)[1], "run=")

    def test_a_record_of_another_tree_runs_the_suite(self):
        fx = self.passed()
        fx[f"artifacts?name=tested-tree-{TREE}"] = {"artifacts": [artifact(10, 77, tree="b" * 40)]}
        self.assertEqual(self.ask(**fx)[1], "run=")

    def test_a_failed_run_runs_the_suite(self):
        self.assertEqual(self.ask(**self.passed(conclusion="failure"))[1], "run=")

    def test_a_run_still_going_runs_the_suite(self):
        self.assertEqual(self.ask(**self.passed(status="in_progress", conclusion=None))[1], "run=")

    def test_a_push_run_is_not_a_pull_request_run(self):
        self.assertEqual(self.ask(**self.passed(event="push"))[1], "run=")

    def test_a_run_of_another_workflow_runs_the_suite(self):
        self.assertEqual(self.ask(**self.passed(path=".github/workflows/other.yml"))[1], "run=")

    def test_a_fork_run_runs_the_suite(self):
        self.assertEqual(self.ask(**self.passed(fork=True))[1], "run=")

    def test_a_skipped_job_does_not_vouch_so_a_reuse_run_never_vouches_for_the_next(self):
        for which in ("tests", "mise"):
            with self.subTest(job=which):
                self.assertEqual(self.ask(**self.passed(**{which: "skipped"}))[1], "run=")

    def test_a_failed_job_in_a_successful_looking_run_runs_the_suite(self):
        self.assertEqual(self.ask(**self.passed(mise="failure"))[1], "run=")

    def test_a_gh_failure_runs_the_suite(self):
        out, written = self.ask(**{"actions/artifacts": "HTTP 502"})
        self.assertEqual(written, "run=")
        self.assertIn("could not tell", out)

    def test_the_newest_qualifying_record_wins_over_an_older_failed_one(self):
        fx = self.passed()
        fx[f"artifacts?name=tested-tree-{TREE}"] = {"artifacts": [artifact(10, 77), artifact(20, 88)]}
        fx["actions/runs/88/jobs"] = jobs()
        fx["actions/runs/88"] = run_row()
        fx["actions/runs/77"] = run_row(conclusion="failure")
        self.assertEqual(self.ask(**fx)[1], "run=88")
        fx["actions/runs/88"] = run_row(conclusion="failure")
        self.assertEqual(self.ask(**fx)[1], "run=")


if __name__ == "__main__":
    unittest.main()
