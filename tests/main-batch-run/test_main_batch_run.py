"""main-batch-run: one manual run on main per merge batch, and one line of its result in the measures file.

A fake `gh` on PATH answers from a state file; every call is logged. The promise under test: it starts the workflow on main (not on a branch), waits
for the run made for main's current head (not an older run), and writes one line with the run's conclusion, red or green, and exits by it.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_main-batch-run"
HEAD = "a" * 40
FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_GH_STATE"]))
open(os.environ["FAKE_GH_CALLS"], "a").write(" ".join(sys.argv[1:]) + "\\n")
a = sys.argv[1:]
if a[0] == "api":
    print(state["head"])
elif a[:2] == ["workflow", "run"]:
    pass
elif a[:2] == ["run", "list"]:
    print(json.dumps(state["runs"]))
elif a[:2] == ["run", "watch"]:
    sys.exit(0 if state["conclusion"] == "success" else 1)
elif a[:2] == ["run", "view"]:
    print(json.dumps({"conclusion": state["conclusion"], "url": "https://example.test/run/9"}))
'''


class MainBatchRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        (d / "bin").mkdir()
        (d / "bin/gh").write_text(FAKE_GH)
        (d / "bin/gh").chmod(0o755)
        self.measures, self.calls, self.state = d / "measures.jsonl", d / "calls", d / "state.json"
        self.set(conclusion="success")

    def set(self, conclusion, runs=None):
        runs = runs if runs is not None else [
            {"databaseId": 8, "headSha": "b" * 40, "createdAt": "2999-01-01T00:00:00Z", "url": "https://example.test/run/8"},   # an older head's run
            {"databaseId": 9, "headSha": HEAD, "createdAt": "2999-01-01T00:00:00Z", "url": "https://example.test/run/9"}]
        self.state.write_text(json.dumps({"head": HEAD, "conclusion": conclusion, "runs": runs}))

    def go(self, *args):
        env = {**os.environ, "PATH": "%s:%s" % (Path(self.tmp.name) / "bin", os.environ["PATH"]), "FAKE_GH_STATE": str(self.state),
               "FAKE_GH_CALLS": str(self.calls), "MAIN_BATCH_MEASURES": str(self.measures)}
        return subprocess.run([sys.executable, str(SCRIPT), *args, "--find-tries", "2", "--find-wait", "0"], env=env, capture_output=True, text=True, timeout=60)

    def rows(self):
        return [json.loads(l) for l in self.measures.read_text().splitlines()] if self.measures.exists() else []

    def test_a_green_batched_run_starts_on_main_and_leaves_one_line(self):
        r = self.go("dotfiles", "--prs", "1249,1252")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("workflow run ci.yml -R cartwmic/dotfiles --ref main", self.calls.read_text())
        (row,) = self.rows()
        self.assertEqual((row["what"], row["repo"], row["head"], row["result"], row["run"], row["prs"]),
                         ("batched main run", "dotfiles", HEAD, "success", "https://example.test/run/9", [1249, 1252]))

    def test_a_red_batched_run_leaves_its_line_and_exits_1(self):
        self.set(conclusion="failure")
        r = self.go("agent-kit")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("unit.yml -R cartwmic/agent-kit", self.calls.read_text())
        self.assertEqual([x["result"] for x in self.rows()], ["failure"])

    def test_no_run_for_mains_head_writes_nothing_and_exits_1(self):
        self.set(conclusion="success", runs=[{"databaseId": 8, "headSha": "b" * 40, "createdAt": "2999-01-01T00:00:00Z", "url": "u"}])
        r = self.go("dotfiles")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.rows(), [])

    def test_a_repo_it_does_not_know_is_wrong_usage(self):
        self.assertEqual(self.go("loop-engine").returncode, 2)


if __name__ == "__main__":
    unittest.main()
