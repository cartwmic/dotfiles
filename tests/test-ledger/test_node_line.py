"""node_line.py: the node line and the node-done sentinel. The child is a real shell command; rows are written by hand."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE_LINE = str(ROOT / "dot_local/share/test-ledger/hook/node_line.py")


class NodeLine(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp(prefix="node-line-")
        self.addCleanup(shutil.rmtree, self.out, True)
        self.rows = os.path.join(self.out, "test-results")
        os.makedirs(self.rows)
        self.env = dict(os.environ, NOSKIP_OUT=self.out, NOSKIP_RUN_ID="RUN-7", NOSKIP_COMMIT="c" * 40, NOSKIP_NODE="node-x")

    def write_rows(self, name, lines):
        with open(os.path.join(self.rows, name), "w", encoding="utf-8") as f:
            f.write("\n".join(lines + [json.dumps({"kind": "totals", "rows": len(lines)})]) + "\n")

    def run_line(self, *cmd):
        return subprocess.run([sys.executable, NODE_LINE, "--", *cmd], capture_output=True, text=True, env=self.env)

    def sentinel(self):
        with open(os.path.join(self.rows, "node-done.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_counts_the_rows_prints_the_line_and_passes_the_exit_on(self):
        self.write_rows("py-1-1.jsonl", [json.dumps({"test_id": "t::a", "result": "passed"}),
                                         json.dumps({"test_id": "t::b", "result": "skipped", "reason": "no browser"}),
                                         json.dumps({"test_id": "t::c", "result": "unrecorded"})])
        proc = self.run_line("sh", "-c", "exit 0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("test-ledger-node: run_id=RUN-7 commit=%s node=node-x ran=3 passed=1 failed=0 skipped=1 wall_s=" % ("c" * 40), proc.stdout)
        self.assertEqual(self.sentinel(), {"run_id": "RUN-7", "node": "node-x", "exit": 0})

    def test_a_suite_exit_69_is_passed_on_and_the_sentinel_says_done_with_69(self):
        proc = self.run_line("sh", "-c", "exit 69")
        self.assertEqual(proc.returncode, 69)
        self.assertIn("ran=0 passed=0 failed=0 skipped=0", proc.stdout)
        self.assertEqual(self.sentinel()["exit"], 69)

    def test_rows_that_do_not_parse_fail_the_node(self):
        with open(os.path.join(self.rows, "py-1-1.jsonl"), "w", encoding="utf-8") as f:
            f.write("not json\n")
        proc = self.run_line("sh", "-c", "exit 0")
        self.assertEqual(proc.returncode, 70, proc.stderr)
        self.assertEqual(self.sentinel()["exit"], 70)

    def test_a_clean_run_prints_ended_early_0(self):
        self.write_rows("py-1-1.jsonl", [json.dumps({"test_id": "t::a", "result": "passed"})])
        proc = self.run_line("sh", "-c", "exit 0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"wall_s=\S+ ended_early=0\n", proc.stdout)

    def test_an_ended_early_file_prints_ended_early_1_and_passes_the_exit_on(self):
        with open(os.path.join(self.rows, "py-1-1.jsonl"), "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(o) + "\n" for o in [
                {"kind": "start", "pid": 1}, {"kind": "started", "test_id": "t::a"},
                {"test_id": "t::a", "result": "passed", "reason": "", "real_path": False}]))
        proc = self.run_line("sh", "-c", "exit 0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.rstrip().endswith("ended_early=1"), proc.stdout)
        self.assertEqual(self.sentinel(), {"run_id": "RUN-7", "node": "node-x", "exit": 0})


if __name__ == "__main__":
    unittest.main()
