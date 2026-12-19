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

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci-reuse.py"
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests/support"))
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process (tests/support/inproc.py)
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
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
        self.state = t / "state"
        self.env = {**os.environ, "PATH": f"{t / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(self.fixture), "XDG_STATE_HOME": str(self.state)}

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, attempt="1", **fixture):
        self.fixture.write_text(json.dumps(fixture))
        self.out.unlink(missing_ok=True)
        r = inproc.run(SCRIPT, "--repo", REPO, "--tree", TREE, "--attempt", attempt, "--github-output", str(self.out), env=self.env, timeout=60, isolated=False)
        self.assertEqual(r.returncode, 0, r.stderr)   # never a failure: a doubt runs the suite, it does not break the run
        return r.stdout, self.out.read_text().strip()

    def passed(self, **over):
        return {f"artifacts?name=tested-tree-{TREE}": {"artifacts": [artifact(10, 77)]},
                "actions/runs/77/jobs?filter=latest": jobs(**{k: v for k, v in over.items() if k in ("tests", "mise")}),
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
        fx["actions/runs/88/jobs?filter=latest"] = jobs()
        fx["actions/runs/88"] = run_row()
        fx["actions/runs/77"] = run_row(conclusion="failure")
        self.assertEqual(self.ask(**fx)[1], "run=88")
        fx["actions/runs/88"] = run_row(conclusion="failure")
        self.assertEqual(self.ask(**fx)[1], "run=")

    def test_a_re_run_attempt_runs_the_suite_even_when_a_qualifying_record_exists(self):
        self.assertEqual(self.ask(**self.passed())[1], "run=77")
        out, written = self.ask(attempt="2", **self.passed())
        self.assertEqual(written, "run=")
        self.assertIn("re-run", out)

    def test_the_jobs_of_the_latest_attempt_are_the_ones_read(self):
        """The fake gh answers by substring and every fixture here keys the jobs by `filter=latest`: a query that drops it finds no jobs and runs the suite, so a reuse
        (test_a_pull_request_run_that_passed_both_jobs_on_the_tree_is_reused) needs it. A failed latest attempt must win."""
        fx = self.passed()
        fx["actions/runs/77/jobs?filter=latest"] = jobs(tests="failure")
        self.assertEqual(self.ask(**fx)[1], "run=")

    def lines(self):
        return [json.loads(line) for line in (self.state / "ci-reuse" / "log.jsonl").read_text().splitlines()]

    def test_every_answer_is_one_json_line_in_the_state_folder(self):
        self.env["GITHUB_RUN_ID"] = "555"
        self.env["GITHUB_EVENT_NAME"] = "push"
        self.ask(**self.passed())
        self.ask(**{f"artifacts?name=tested-tree-{TREE}": {"artifacts": []}})
        self.ask(attempt="2", **self.passed())
        self.ask(**{"actions/artifacts": "HTTP 502"})
        rows = self.lines()
        self.assertEqual([(r["decision"], r["run"], r["attempt"]) for r in rows], [("reuse", 77, "1"), ("run", None, "1"), ("run", None, "2"), ("run", None, "1")])
        self.assertTrue(all(r["tree"] == TREE and r["repo"] == REPO and r["workflow_run"] == "555" and r["event"] == "push" and r["ts"].endswith("Z") for r in rows))
        self.assertIn("no pull_request run recorded", rows[1]["why"][0])
        self.assertIn("re-run", rows[2]["why"][0])
        self.assertIn("could not tell", rows[3]["why"][0])

    def test_without_a_tree_the_tree_of_head_here_is_looked_up(self):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        (repo / "f").write_text("x")
        git("add", "f")
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")
        tree = git("rev-parse", "HEAD^{tree}")
        fixture = {f"artifacts?name=tested-tree-{tree}": {"artifacts": [artifact(10, 77, tree=tree)]},
                   "actions/runs/77/jobs?filter=latest": jobs(), "actions/runs/77": run_row()}
        self.fixture.write_text(json.dumps(fixture))
        r = subprocess.run([sys.executable, str(SCRIPT), "--repo", REPO, "--attempt", "1"], capture_output=True, text=True, env=self.env, cwd=repo, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reuse 77", r.stdout)

    def test_a_log_that_cannot_be_written_does_not_change_the_answer(self):
        blocker = Path(self.tmp.name) / "blocker"
        blocker.write_text("a file, not a folder")
        self.env["XDG_STATE_HOME"] = str(blocker)
        out, written = self.ask(**self.passed())
        self.assertEqual(written, "run=77")


class Workflow(unittest.TestCase):
    """The wiring in ci.yml that the script cannot check for itself."""
    TEXT = WORKFLOW.read_text()

    def plan_step(self):
        i = self.TEXT.index("      - id: reuse")
        return self.TEXT[i:self.TEXT.index("\n      - name:", i + 1)]

    def test_the_step_passes_the_attempt_so_a_re_run_cannot_reuse(self):
        self.assertIn('--attempt "$GITHUB_RUN_ATTEMPT"', self.plan_step())

    def test_a_crash_of_the_step_runs_the_suite_instead_of_failing_the_run(self):
        self.assertIn("continue-on-error: true", self.plan_step())

    def test_the_answer_log_is_kept_as_an_artifact(self):
        self.assertIn("XDG_STATE_HOME", self.plan_step())
        self.assertIn("name: ci-reuse-log", self.TEXT)
        self.assertIn("state/ci-reuse/log.jsonl", self.TEXT)

    def test_the_heavy_jobs_wait_for_plan_and_run_only_without_a_found_run(self):
        for job in ("tests", "tests-pool-3", "mise-tests"):
            header = self.TEXT.split(f"\n  {job}:\n")[1].split("    steps:")[0]
            self.assertIn("needs: plan", header)
            self.assertIn("if: ${{ !cancelled() && (needs.plan.result == 'success' || needs.plan.result == 'skipped') && needs.plan.outputs.run == '' }}", header)

    def test_ci_ok_checks_the_jobs_for_each_event(self):
        job = self.TEXT.split("\n  ci-ok:\n")[1]
        self.assertIn("if: ${{ always() }}", job)
        self.assertIn("NEEDS: ${{ toJSON(needs) }}", job)
        suite = ["tests", "tests-pool-3", "suite-time-budget", "mise-tests"]
        names = ["plan", "fast", *suite, "release-pins"]
        self.assertCountEqual(job.split("needs: [")[1].split("]")[0].split(", "), names)
        check = textwrap.dedent(job.split("        run: |\n")[1])

        def verify(event, expected, run="", ref="refs/heads/main", **changes):
            results = dict.fromkeys(names, "success")
            results["plan" if event == "pull_request" else "fast"] = "skipped"
            results.update(changes)
            needs = {name: {"result": result} for name, result in results.items()}
            if run or results["plan"] == "success":
                needs["plan"]["outputs"] = {"run": run}
            done = subprocess.run([sys.executable, "-c", check], capture_output=True, text=True,
                                  env={**os.environ, "NEEDS": json.dumps(needs), "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref})
            self.assertEqual(done.returncode, expected, (event, results, run, done.stdout, done.stderr))
            self.assertEqual(json.loads(done.stdout), {"event_name": event, "ref": ref, "plan.outputs.run": run, **results})

        for event in ("pull_request", "push", "workflow_dispatch"):
            verify(event, 0)
            for name in names:
                for result in ("failure", "cancelled", "skipped"):
                    if result == "skipped" and (name == "plan" or (name == "fast" and event != "pull_request")):
                        continue
                    verify(event, 1, **{name: result})
        skipped = dict.fromkeys(suite, "skipped")
        verify("push", 0, "77", **skipped)
        verify("push", 0, "77", **{"mise-tests": "skipped"})
        verify("push", 0, plan="skipped")
        verify("workflow_dispatch", 0, plan="skipped")
        verify("workflow_dispatch", 0, ref="refs/heads/main")
        verify("workflow_dispatch", 1, ref="refs/heads/some-branch")
        verify("workflow_dispatch", 1, ref="")
        verify("pull_request", 0, ref="refs/pull/42/merge")
        for name in names:
            verify("push", 1, "77", **{**skipped, name: "failure"})
        verify("push", 1, "77", **skipped, plan="skipped")
        verify("push", 1, "77", **skipped, **{"release-pins": "skipped"})
        verify("workflow_dispatch", 1, "77", **skipped)
        verify("pull_request", 1, "77", **skipped)
        verify("unknown", 1)


if __name__ == "__main__":
    unittest.main()
