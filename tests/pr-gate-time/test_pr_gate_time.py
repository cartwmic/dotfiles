"""scripts/pr-gate-time.py: one measure line per merged pull request, never twice, from what `gh` says about the CI runs."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/pr-gate-time.py"
WORKFLOW = ".github/workflows/ci.yml"

# A fake `gh`: it answers from $FAKE_GH, a JSON file of {"pr": {...}, "prs": [...], "runs": {"<sha>|<event>": [...]}, "jobs": {"<run id>": [...]}, "fail": bool}.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d = json.load(open(os.environ["FAKE_GH"]))
a = sys.argv[1:]
if d.get("fail"):
    sys.stderr.write("HTTP 502\\n"); sys.exit(1)
if a[:2] == ["pr", "view"]:
    print(json.dumps(d["pr"]))
elif a[:2] == ["pr", "list"]:
    print(json.dumps(d["prs"]))
elif a[0] == "api" and "/actions/runs?" in a[1]:
    q = dict(p.split("=") for p in a[1].split("?")[1].split("&"))
    print(json.dumps({"workflow_runs": d["runs"].get(q["head_sha"] + "|" + q["event"], [])}))
elif a[0] == "api" and "/jobs" in a[1]:
    rid = a[1].split("/runs/")[1].split("/")[0]
    print(json.dumps({"jobs": d["jobs"][rid]}))
else:
    sys.stderr.write("fake gh: no answer for %r\\n" % a); sys.exit(1)
"""


def job(seconds, conclusion="success", full=False, name="tests"):
    steps = [{"name": "Record the tree this run passed in full", "conclusion": "success" if full else "skipped"}]
    return {"name": name, "conclusion": conclusion, "started_at": "2026-11-30T10:00:00Z", "completed_at": "2026-11-30T10:%02d:%02dZ" % divmod(seconds, 60), "steps": steps}


def run(rid, conclusion="success"):
    return {"id": rid, "path": WORKFLOW, "status": "completed", "conclusion": conclusion}


class PrGateTime(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        gh = self.dir / "bin/gh"
        gh.parent.mkdir()
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.out = self.dir / "measures.jsonl"
        self.data = self.dir / "gh.json"

    def call(self, *args, data=None):
        self.data.write_text(json.dumps(data))
        env = {**os.environ, "PATH": "%s:%s" % (self.dir / "bin", os.environ["PATH"]), "FAKE_GH": str(self.data)}
        return subprocess.run([sys.executable, str(SCRIPT), "--out", str(self.out), *args], capture_output=True, text=True, env=env, timeout=60)

    def lines(self):
        return [json.loads(x) for x in self.out.read_text().splitlines()] if self.out.exists() else []

    def pr(self, n=7, merged=True):
        return {"number": n, "title": "t", "mergedAt": "2026-11-30T11:00:00Z" if merged else None, "headRefOid": "h" * 40, "mergeCommit": {"oid": "m" * 40} if merged else None}

    def world(self, **over):
        d = {"pr": self.pr(), "prs": [self.pr(7), self.pr(8)], "runs": {"h" * 40 + "|pull_request": [run(1), run(2)], "m" * 40 + "|push": [run(3)]},
             "jobs": {"1": [job(500)], "2": [job(41)], "3": [job(1300)]}}
        d.update(over)
        return d

    def test_a_merged_pr_gets_its_tests_job_seconds_from_the_last_run_and_the_mode(self):
        r = self.call("--pr", "7", data=self.world())
        self.assertEqual(r.returncode, 0, r.stderr)
        first = self.lines()[0]
        self.assertEqual((first["kind"], first["repo"], first["pr"], first["tests_job_seconds"], first["mode"], first["run"]), ("pr-gate-time", "dotfiles", 7, 41, "selected", 2))
        self.assertEqual(first["head"], "h" * 40)

    def test_a_run_that_recorded_the_whole_suite_is_logged_as_full(self):
        self.call("--pr", "7", data=self.world(jobs={"1": [job(500)], "2": [job(1200, full=True)], "3": [job(1300)]}))
        self.assertEqual(self.lines()[0]["mode"], "full")
        self.assertEqual(self.lines()[0]["tests_job_seconds"], 1200)

    def test_the_main_run_after_the_merge_is_logged_with_its_tests_conclusion(self):
        self.call("--pr", "7", data=self.world(jobs={"1": [job(500)], "2": [job(41)], "3": [job(1300, conclusion="failure")]}))
        main = [x for x in self.lines() if x["kind"] == "main-after-merge"][0]
        self.assertEqual((main["pr"], main["tests_conclusion"], main["merge_commit"]), (7, "failure", "m" * 40))

    def test_it_never_writes_a_line_twice(self):
        for _ in range(3):
            self.call("--recent", "10", data=self.world())
        kinds = sorted((x["kind"], x["pr"]) for x in self.lines())
        self.assertEqual(kinds, sorted({("pr-gate-time", 7), ("pr-gate-time", 8), ("main-after-merge", 7), ("main-after-merge", 8)}))

    def test_a_pr_whose_run_has_not_finished_is_left_for_the_next_sweep(self):
        data = self.world(runs={"h" * 40 + "|pull_request": [{"id": 9, "path": WORKFLOW, "status": "in_progress", "conclusion": None}]})
        r = self.call("--pr", "7", data=data)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.lines(), [])
        self.assertIn("no finished `tests` job", r.stderr)
        self.call("--pr", "7", data=self.world())
        self.assertEqual(len(self.lines()), 2)

    def test_a_pr_that_is_not_merged_is_named_and_logged_as_nothing(self):
        r = self.call("--pr", "7", data=self.world(pr=self.pr(merged=False)))
        self.assertEqual(self.lines(), [])
        self.assertIn("#7 is not merged", r.stderr)

    def test_a_gh_failure_is_said_and_writes_nothing(self):
        r = self.call("--recent", "5", data={"fail": True})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.lines(), [])
        self.assertIn("pr-gate-time: gh pr list failed", r.stderr)

    def test_a_skipped_main_job_is_logged_as_skipped_and_another_workflows_run_is_ignored(self):
        other = {"id": 5, "path": ".github/workflows/other.yml", "status": "completed", "conclusion": "success"}
        data = self.world(runs={"h" * 40 + "|pull_request": [other, run(2)], "m" * 40 + "|push": [run(3)]}, jobs={"2": [job(41)], "3": [job(0, conclusion="skipped")]})
        self.call("--pr", "7", data=data)
        by = {x["kind"]: x for x in self.lines()}
        self.assertEqual(by["pr-gate-time"]["run"], 2)
        self.assertEqual(by["main-after-merge"]["tests_conclusion"], "skipped")

    def test_bad_arguments_exit_2(self):
        r = self.call(data=self.world())
        self.assertEqual(r.returncode, 2, r.stderr)


if __name__ == "__main__":
    unittest.main()
