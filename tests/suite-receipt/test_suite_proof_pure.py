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


# One fully valid receipt, then one field changed per case. The constants are suite-proof.ts's (SUITE, PARSER, WATCHES, the kgate prefix of
# legArgv); the shard tail comes from podCommand, because legArgv is not exported. Every case runs in this one node process.
REASONS_NODE = r"""
const crypto = require("crypto");
const { loadTs } = require(process.argv[1]);
const m = loadTs(process.argv[2]);
const sha = (x) => crypto.createHash("sha256").update(x).digest("hex");
const SHARD = "1/2", SUITE = "tests/t3-workflows", PARSER = "unittest-counted";
const WATCHES = ["scripts/ci-par.py", "scripts/ci-suite", "tests/t3-workflows"];
const full = m.podCommand(SHARD, "R", "N", false);
const legInner = full.slice(full.lastIndexOf("--") + 1);
const legArgv = ["kgate", "--cpu", "4", "--mem", "1Gi", "--mem-limit", "1Gi", "--", ...legInner];
const key = "a".repeat(64), bindingSha = "b".repeat(64), output = Buffer.from("OBL-SKIPS 0\n");
const pin = { tree: "c".repeat(40), head: "d".repeat(40), cwd: "/work/tree", runnerSha: "1".repeat(64), wrapperSha: "2".repeat(64),
  helperSha: "3".repeat(64), kgateSha: "4".repeat(64) };
function receipt(deadlineOff) {
  const watch = Object.fromEntries(WATCHES.map((w) => [w, "5".repeat(64)]));
  const inputs = { suite: SUITE, binding: bindingSha, head: pin.head, tree: pin.tree, parser: PARSER, cwd: pin.cwd, rel_cwd: ".", argv: legArgv,
    runner: pin.runnerSha, wrapper: pin.wrapperSha, helper: pin.helperSha, kgate: pin.kgateSha, watch };
  if (deadlineOff) inputs.deadline_off = true;
  const run = { ok: true, reasons: [], exit: 0, skip_parser: PARSER, skips: 0, home_removed: true, cmd: legInner, env_names: [],
    nonce: key + "-" + "e".repeat(32), runner_sha256: pin.runnerSha, output_bytes: output.length, output_sha256: sha(output),
    env_sha256: sha("{}"), cgroup: "0::/user.slice", cgroup_sha256: sha("0::/user.slice"), hostname: "kgate-1-2",
    watched_before: { ...watch }, watched_after: { ...watch }, deadline_off: deadlineOff, deadline_s: deadlineOff ? null : 300 };
  return { ok: true, key, suite: SUITE, tree: pin.tree, rel_cwd: ".", argv: legArgv, obl: { inputs, receipt: run, pod: "kgate-1-2", node: "node-1" } };
}
function mutate(deadlineOff, change) {
  const top = receipt(deadlineOff);
  change(top.obl.inputs, top.obl.receipt);
  return m.receiptReasons(top, pin, SHARD, key, bindingSha, output, deadlineOff);
}
const out = {
  valid_on: mutate(true, () => {}),
  valid_off: mutate(false, () => {}),
  valid_off_lower_cap: mutate(false, (i, r) => { r.deadline_s = 2; }),
  inputs_off_is_false: mutate(false, (i) => { i.deadline_off = false; }),
  run_says_off_when_not_off: mutate(false, (i, r) => { r.deadline_off = true; }),
  run_says_on_when_off: mutate(true, (i, r) => { r.deadline_off = false; }),
  deadline_s_zero: mutate(false, (i, r) => { r.deadline_s = 0; }),
  deadline_s_301: mutate(false, (i, r) => { r.deadline_s = 301; }),
  deadline_s_nan: mutate(false, (i, r) => { r.deadline_s = NaN; }),
  deadline_s_null_when_not_off: mutate(false, (i, r) => { r.deadline_s = null; }),
  deadline_s_number_when_off: mutate(true, (i, r) => { r.deadline_s = 300; }),
};
process.stdout.write(JSON.stringify(out));
"""

# Each guard case must give exactly its own reason, and the two valid receipts must give none.
GUARD_CASES = {
    "valid_on": [],
    "valid_off": [],
    "valid_off_lower_cap": [],
    "inputs_off_is_false": ["receipt-deadline-inputs"],
    "run_says_off_when_not_off": ["receipt-deadline-off"],
    "run_says_on_when_off": ["receipt-deadline-off"],
    "deadline_s_zero": ["receipt-deadline-s"],
    "deadline_s_301": ["receipt-deadline-s"],
    "deadline_s_nan": ["receipt-deadline-s"],
    "deadline_s_null_when_not_off": ["receipt-deadline-s"],
    "deadline_s_number_when_off": ["receipt-deadline-s"],
}


class ReceiptReasons(unittest.TestCase):
    def test_each_guard_case_gives_exactly_its_own_reason(self):
        done = subprocess.run(["node", "-e", REASONS_NODE, str(LOADER), str(TS)], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        got = json.loads(done.stdout)
        self.assertEqual(sorted(got), sorted(GUARD_CASES))
        for name, reasons in GUARD_CASES.items():
            with self.subTest(case=name):
                self.assertEqual(got[name], reasons)


if __name__ == "__main__":
    unittest.main()
