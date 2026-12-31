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
    linux = [{"name": f"linux-{n}", "conclusion": tests} for n in range(1, 12)]
    mac = [{"name": "mise-tests", "conclusion": mise}]
    checks = [{"name": name, "conclusion": "success"} for name in ("ci-ok", "pr-checks")]
    return {"jobs": linux + mac + checks}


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

    def test_missing_shard_or_required_check_cannot_vouch_for_a_tree(self):
        for i, row in enumerate(jobs()["jobs"]):
            with self.subTest(job=row["name"]):
                fx = self.passed()
                fx["actions/runs/77/jobs?filter=latest"]["jobs"].pop(i)
                self.assertEqual(self.ask(**fx)[1], "run=")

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

    def test_pr_reader_requires_one_run_and_keeps_successes_on_failed_only_reruns(self):
        program = """
            import assert from "node:assert/strict";
            import {requiredBudget, checksAreClean, budgetFromChecks}
              from "./dot_local/share/agent-harness/workflow_clients/github-checks.ts";
            const repo = "cartwmic/dotfiles";
            const url = "https://github.com/" + repo + "/actions/runs/";
            const run = {id: 77, head_sha: "abc", run_attempt: 2, repository: {full_name: repo},
                         status: "completed", conclusion: "success"};
            const jobs = [
                ["pr-checks", 1, "success"], ["linux-2", 1, "failure"], ["ci-ok", 1, "failure"],
                ["linux-2", 2, "success"], ["ci-ok", 2, "success"],
            ].map(([name, run_attempt, conclusion], i) => ({
                name, run_attempt, conclusion, status: "completed", run_id: 77, head_sha: "abc",
                id: i+1, details_url: url + "77/job/" + (i+1),
            }));
            const rollup = jobs.map(j => ({...j, detailsUrl: j.details_url}));
            const [pr, , , linux, ok] = rollup;
            assert.equal(checksAreClean([pr, linux, ok], repo).ok, true);
            assert.equal(requiredBudget([ok]).state, "refuse");
            assert.equal(requiredBudget([ok, {...pr, conclusion: "skipped"}]).state, "refuse");
            assert.equal(requiredBudget([ok, {...pr, detailsUrl: url+"78/job/1"}]).state, "refuse");
            const pages = [{total_count: jobs.length, check_runs: jobs}];
            const read = history => budgetFromChecks(rollup, pages, "abc",
                [{run, jobs: history, jobsTotalCount: jobs.length}]).state;
            assert.equal(read(jobs), "ok");
            assert.equal(read(jobs.slice(1)), "refuse");
            assert.equal(budgetFromChecks(rollup, pages, "abc").state, "refuse");
        """
        subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", program],
                       cwd=ROOT, check=True, timeout=15)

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
        for job in ("tests", "mise-tests"):
            header = self.TEXT.split(f"\n  {job}:\n")[1].split("    steps:")[0]
            self.assertIn("needs: plan", header)
            self.assertIn("if: ${{ !cancelled() && (needs.plan.result == 'success' || needs.plan.result == 'skipped') && needs.plan.outputs.run == '' }}", header)

    def test_ci_ok_checks_the_jobs_for_each_event(self):
        job = self.TEXT.split("\n  ci-ok:\n")[1]
        self.assertIn("if: ${{ always() }}", job)
        self.assertIn("NEEDS: ${{ toJSON(needs) }}", job)
        suite = ["tests", "mise-tests", "blood"]
        names = ["plan", "pr-checks", *suite]
        self.assertCountEqual(job.split("needs: [")[1].split("]")[0].split(", "), names)
        check = textwrap.dedent(job.rsplit("        run: |\n", 1)[1])

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        gh = root / "gh"
        gh.write_text(GH)
        gh.chmod(0o755)
        repo = "cartwmic/dotfiles"
        owner = {"full_name": repo, "owner": {"id": 8123}}
        merge, head = "a" * 40, "b" * 40
        mac = dict(name="mise-tests", id=73, run_id=77, run_attempt=2, head_sha=head,
                   status="completed", conclusion="cancelled", runner_id=0, runner_name="",
                   runner_group_id=0, runner_group_name="", steps=[], labels=["macos-15-intel"],
                   created_at="2026-12-28T18:59:07Z", started_at="2026-12-28T18:59:07Z",
                   completed_at="2026-12-28T19:14:09Z")
        passed = dict(context="mini/mise-tests/77/2", description=f"reviewed {merge} job 73",
                      creator={"id": 8123}, state="success")
        env = {"PATH": f"{root}:{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(root / "api"),
               "GITHUB_EVENT_PATH": str(root / "event"), "GITHUB_REPOSITORY": repo,
               "GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_SHA": merge}

        def verify(event, expected, run="", ref="refs/heads/main", blood_changed="true",
                   statuses=(), rows=(mac,), source=owner, repository=owner, notice=True, **changes):
            pr = {"number": 42, "head": {"repo": source, "sha": head}, "base": {"repo": owner, "ref": "main"},
                  "merge_commit_sha": merge}
            (root / "event").write_text(json.dumps({"repository": repository, "pull_request": pr}))
            (root / "api").write_text(json.dumps({
                f"repos/{repo}/commits/{merge}/statuses": [statuses],
                f"repos/{repo}/check-runs/73/annotations": [
                    {"message": "The job was not acquired by Runner of type hosted even after multiple attempts"}
                ] if notice else [],
                f"repos/{repo}/actions/runs/77/attempts/2/jobs": {"total_count": len(rows), "jobs": rows},
            }))
            results = dict.fromkeys(names, "success")
            results["plan" if event == "pull_request" else "pr-checks"] = "skipped"
            if event == "pull_request" and blood_changed == "false" and "blood" not in changes:
                results["blood"] = "skipped"
            results.update(changes)
            needs = {name: {"result": result} for name, result in results.items()}
            if run or results["plan"] == "success":
                needs["plan"]["outputs"] = {"run": run}
            if event == "pull_request" and blood_changed is not None:
                needs["pr-checks"]["outputs"] = {"blood_changed": blood_changed}
            done = subprocess.run([sys.executable, "-c", check], capture_output=True, text=True,
                                  timeout=5 if statuses and statuses[0]["state"] == "pending" else None,
                                  env={**env, "NEEDS": json.dumps(needs), "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref})
            self.assertEqual(done.returncode, expected, (event, results, run, blood_changed, done.stdout, done.stderr))
            self.assertEqual(json.loads(done.stdout), {"event_name": event, "ref": ref, "plan.outputs.run": run, **results})

        for event in ("pull_request", "push", "workflow_dispatch"):
            verify(event, 0)
            for name in names:
                for result in ("failure", "cancelled", "skipped"):
                    if result == "skipped" and ((name == "plan" and event == "pull_request") or (name == "pr-checks" and event != "pull_request")):
                        continue
                    verify(event, 1, **{name: result})
        verify("pull_request", 0, ref="refs/pull/42/merge", blood_changed="false")
        verify("pull_request", 1, ref="refs/pull/42/merge", blood_changed="false", blood="success")
        verify("pull_request", 1, ref="refs/pull/42/merge", blood_changed="false", blood="failure")
        verify("pull_request", 1, ref="refs/pull/42/merge", blood_changed="true", blood="skipped")
        verify("pull_request", 1, ref="refs/pull/42/merge", blood_changed="")
        verify("pull_request", 1, ref="refs/pull/42/merge", blood_changed=None)
        skipped = dict.fromkeys(suite, "skipped")
        verify("push", 0, "77", **skipped)
        verify("push", 1, "77", **{"mise-tests": "skipped"})
        verify("push", 1, "77", tests="skipped", **{"mise-tests": "skipped"})
        verify("push", 1, plan="skipped")
        verify("workflow_dispatch", 1, plan="skipped")
        verify("workflow_dispatch", 0, ref="refs/heads/main")
        verify("workflow_dispatch", 1, ref="refs/heads/some-branch")
        verify("workflow_dispatch", 1, ref="")
        verify("pull_request", 0, ref="refs/pull/42/merge")
        for name in names:
            verify("push", 1, "77", **{**skipped, name: "failure"})
        verify("push", 1, "77", **skipped, plan="skipped")
        verify("workflow_dispatch", 1, "77", **skipped)
        verify("pull_request", 1, "77", **skipped)
        verify("push", 1, "77", ref="refs/heads/branch", **skipped)
        for invalid in ("0", " ", "unverified", "-1"):
            verify("push", 1, invalid, **skipped)
        verify("unknown", 1)

        def verdict(expected, hosted="cancelled", statuses=(passed,), **kwargs):
            kwargs.setdefault("rows", [dict(mac, conclusion=hosted)])
            verify("pull_request", expected, ref="refs/pull/42/merge", statuses=statuses,
                   **{"mise-tests": hosted}, **kwargs)

        verdict(0)
        verdict(0, hosted="abandoned", rows=[mac])
        verdict(1, hosted="abandoned", rows=[mac], notice=False)
        verdict(1, repository=dict(owner, full_name="other/dotfiles"))
        for invalid in (None, 0, -1, True, 8123.0, "8123", 8124):
            verdict(1, repository=dict(owner, owner={"id": invalid}))
        verdict(0, rows=[dict(mac, completed_at="2026-12-28T19:14:07Z")])
        verdict(1, hosted="failure")
        verdict(1, tests="failure")
        verdict(1, blood="failure")
        verdict(1, source=dict(owner, full_name="other/dotfiles"))
        verdict(1, rows=[mac, mac])
        verdict(1, rows=[])
        for change in (dict(runner_id=1), dict(runner_name="Runner"), dict(steps=[{}]),
                       dict(run_attempt=1), dict(run_id=78), dict(head_sha=merge), dict(id=74),
                       dict(conclusion="failure"), dict(completed_at="2026-12-28T19:14:06Z")):
            with self.subTest(change=change):
                verdict(1, rows=[dict(mac, **change)])
        for change in (dict(creator={"id": 1}), dict(state="error"),
                       dict(description=f"reviewed {head} job 73")):
            with self.subTest(change=change):
                verdict(1, statuses=[dict(passed, **change)])
        failed = dict(passed, state="failure")
        for previous in ("mini/mise-tests/77/1", "MINI/mise-tests/66/3"):
            old = dict(failed, context=previous, description=f"reviewed {merge} job 11")
            for hosted, current in (("success", []), ("cancelled", [passed])):
                with self.subTest(hosted=hosted, previous=previous):
                    verdict(1, hosted=hosted, statuses=current + [old])
                    verdict(0, hosted=hosted, statuses=current + [dict(old, state="error")])
                    verdict(0, hosted=hosted, statuses=current + [dict(old, creator={"id": 1})])
        verdict(1, notice=False)
        verdict(1, statuses=[], rows=[dict(mac, runner_id=4)])
        verdict(0, statuses=[passed, dict(passed, state="pending")])
        verdict(1, statuses=[passed, passed])
        verdict(1, statuses=[failed, passed])
        verdict(1, hosted="success", statuses=[failed])
        unavailable = [dict(passed, state="error"), dict(passed, state="pending")]
        verdict(0, hosted="success", statuses=unavailable)
        verdict(0, hosted="success", statuses=unavailable[1:])
        verdict(1, statuses=unavailable)
        verdict(0, hosted="success", statuses=[])


if __name__ == "__main__":
    unittest.main()
