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
        # `tests-shard` (the four shards of the full suite) and `mise-tests` wait for plan; `tests` (the aggregator) waits for plan and the shards
        self.assertEqual(self.TEXT.count("needs: plan"), 2)
        self.assertEqual(self.TEXT.count("needs: [plan, tests-shard]"), 1)
        # and never on a pull request, which gets only the fast job
        self.assertEqual(self.TEXT.count("if: ${{ !cancelled() && github.event_name != 'pull_request' && needs.plan.outputs.run == '' }}"), 3)

    def job(self, name):
        """The text of job `name` in ci.yml: from its header to the comment block that opens the next job."""
        i = self.TEXT.index(f"\n  {name}:\n")
        ends = [x for x in (self.TEXT.find("\n  # ", i + 1), self.TEXT.find("\n  release-pins:\n", i + 1)) if x > 0]
        return self.TEXT[i:min(ends)]

    def test_the_full_suite_is_four_shards_that_never_cancel_each_other_and_always_end_green(self):
        shard = self.job("tests-shard")
        self.assertIn("fail-fast: false", shard)
        self.assertIn("shard: [1, 2, 3, 4]", shard)
        self.assertIn("CI_SHARD: ${{ matrix.shard }}/4", shard)
        after = shard.split("scripts/ci-linux.sh 2>&1 | tee")[1]
        self.assertIn("exit 0", after.split("- name:")[0], "the shard's step must end green: only the job named tests goes red")
        self.assertIn("if: ${{ always() }}", after, "the report is kept even when a step failed")

    def test_the_required_check_named_tests_is_the_aggregator_and_its_failing_step_is_a_linux_checks_step(self):
        tests = self.job("tests")
        self.assertIn("needs: [plan, tests-shard]", tests)
        self.assertIn("!cancelled()", tests.split("steps:")[0])   # runs (and goes red) when a shard job failed
        self.assertRegex(tests, r'- name: "Linux checks: [^"]*scripts/check-shards\.py\)"\n        run: python3 scripts/check-shards\.py --shards 4 ')
        self.assertEqual(tests.count('- name: "Linux checks'), 1)   # ci-main-status reads a red `tests` whose failed steps all start so

    def test_the_wall_time_line_is_printed_once_by_a_step_that_runs_after_a_failure_and_can_read_the_run(self):
        tests = self.job("tests")
        self.assertEqual(self.TEXT.count("full-suite wall time: $(("), 1)
        step = tests[tests.index("Print the full-suite wall time"):]
        self.assertIn("if: ${{ !cancelled() }}", step)
        self.assertIn("GH_TOKEN: ${{ github.token }}", step)
        self.assertIn("GITHUB_STEP_SUMMARY", step)
        perms = tests.split("steps:")[0]
        self.assertIn("contents: read", perms)   # a job's own permissions replace the top-level block: checkout still needs this
        self.assertIn("actions: read", perms)


if __name__ == "__main__":
    unittest.main()
