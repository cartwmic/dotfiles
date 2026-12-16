#!/usr/bin/env python3
"""Pure checks of suite-proof.ts's guard additions (the off flag in the pod command, the pinned wrapper text), plus one real run of the
checked wrapper's refusal row against a real temp state folder. No mocks, no stand-ins.

    python3 tests/suite-receipt/test_suite_proof_pure.py
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TS = REPO / "dot_local/share/agent-harness/workflow_clients/suite-proof.ts"
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
ROW_FIELDS = {"lane", "wall_s", "starts", "cpu_util", "deadline_off", "sub", "outcome", "exit", "utc", "thread", "job", "seconds"}

NODE = r"""
const { loadTs } = require(process.argv[1]);
const m = loadTs(process.argv[2]);
process.stdout.write(JSON.stringify({
  on: m.podCommand("1/2", "RUNNER", "NONCE", true),
  off: m.podCommand("1/2", "RUNNER", "NONCE", false),
  wrapper: m.pinnedWrapper(),
}));
"""


def node_values():
    done = subprocess.run(["node", "-e", NODE, str(LOADER), str(TS)], capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError(done.stderr)
    return json.loads(done.stdout)


class PodCommand(unittest.TestCase):
    def test_the_off_flag_sits_right_after_the_nonce_pair(self):
        vals = node_values()
        self.assertEqual(vals["on"][vals["on"].index("--nonce") + 2], "--deadline-off")
        self.assertEqual(vals["off"], [x for x in vals["on"] if x != "--deadline-off"])

    def test_without_the_flag_the_command_has_no_guard_argument(self):
        self.assertNotIn("--deadline-off", node_values()["off"])


class RefusalRow(unittest.TestCase):
    def test_a_refusal_row_carries_the_four_fields_in_the_real_log(self):
        wrapper = node_values()["wrapper"]
        with tempfile.TemporaryDirectory() as state:
            env = dict(os.environ, XDG_STATE_HOME=state, SUITE_RECEIPT_DEADLINE_OFF="1")
            missing = str(Path(state) / "no-such-proof_receipt.py")
            done = subprocess.run(["python3", "-I", "-c", wrapper, "0" * 64, missing, "0" * 64, "--suite", "tests/x", "--", "kgate"],
                                  env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 3, done.stderr)
            rows = [json.loads(x) for x in (Path(state) / "agent-ops" / "suite-receipts.jsonl").read_text().splitlines()]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertTrue(ROW_FIELDS <= set(row), set(row))
            self.assertEqual((row["lane"], row["starts"], row["cpu_util"], row["deadline_off"]), ("obl-proof", 0, None, True))
            self.assertIsInstance(row["wall_s"], float)
            self.assertEqual(row["wall_s"], row["seconds"])


if __name__ == "__main__":
    unittest.main()
