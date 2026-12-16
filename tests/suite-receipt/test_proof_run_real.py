#!/usr/bin/env python3
"""Thin real-caller tests for the proof runner: the real runner as a real subprocess, real pipes and real files. No mocks, no sleeps.

    python3 tests/suite-receipt/test_proof_run_real.py
"""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[2]
KERNEL = REPO / "dot_local/share/agent-harness/obligation_kernel"
RUNNER = KERNEL / "proof_run.py"
LOUD_BOUND = 60   # a safety bound only: every wait below is on a pipe, never on the clock


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


receipt = load("proof_receipt_real", KERNEL / "proof_receipt.py")
helper = load("suite_receipt_real", REPO / "dot_local/bin/executable_suite-receipt")
BLOCK_ON_STDIN = "import sys; sys.stdout.write('OBL-SKIPS 0\\n'); sys.stdout.flush(); sys.stdin.read()"


def last_receipt(stdout):
    line = stdout.rstrip(b"\n").rsplit(b"\n", 1)[-1]
    return json.loads(line[len(b"OBL-RECEIPT "):].decode())


class Deadline(unittest.TestCase):
    def test_a_run_past_its_deadline_is_killed_and_its_receipt_says_deadline(self):
        # The child blocks reading a pipe whose write end this test keeps open and never writes to.
        read_end, write_end = os.pipe()
        try:
            cmd = [sys.executable, "-c", BLOCK_ON_STDIN]
            done = subprocess.run([sys.executable, "-I", str(RUNNER), "--skip-parser", "declared", "--nonce", "n", "--deadline-s", "1", "--", *cmd],
                                  stdin=read_end, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=LOUD_BOUND)
        finally:
            os.close(read_end)
            os.close(write_end)
        self.assertNotEqual(done.returncode, 0)
        rec = last_receipt(done.stdout)
        self.assertIn("deadline", rec["reasons"])
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["deadline_s"], 1)
        self.assertFalse(rec["deadline_off"])
        self.assertTrue(rec["home_removed"])


class OffSwitch(unittest.TestCase):
    def run_runner(self, extra_args=(), env_off=False):
        env = dict(os.environ)
        env.pop("SUITE_RECEIPT_DEADLINE_OFF", None)
        if env_off:
            env["SUITE_RECEIPT_DEADLINE_OFF"] = "1"
        cmd = ["sh", "-c", "echo OBL-SKIPS 0"]
        done = subprocess.run([sys.executable, "-I", str(RUNNER), "--skip-parser", "declared", "--nonce", "n", *extra_args, "--", *cmd],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=LOUD_BOUND)
        return done, cmd

    def test_the_switch_keeps_the_output_intact_and_is_recorded(self):
        for extra, env_off in (((), True), (("--deadline-off",), False)):
            with self.subTest(extra=extra, env_off=env_off):
                done, cmd = self.run_runner(extra, env_off)
                self.assertEqual(done.returncode, 0, done.stdout)
                output, rec = receipt.split_receipt(done.stdout)
                self.assertIsNotNone(output)
                want = {"nonce": "n", "runner_sha": hashlib.sha256(RUNNER.read_bytes()).hexdigest(), "parser": "declared", "cmd": cmd,
                        "env": {}, "watch": {}, "pod": socket.gethostname(), "deadline_off": True}
                self.assertEqual(receipt.check_receipt(rec, output, want), [])
                self.assertIs(rec["deadline_off"], True)
                self.assertIsNone(rec["deadline_s"])
                self.assertNotIn("idle-cpu", rec["reasons"])


class Writer(unittest.TestCase):
    def test_a_line_is_written_once_and_a_failed_write_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "agent-ops", "suite-receipts.jsonl")
            self.assertTrue(helper.write_line(path, helper.receipt_line("run", "pass", 0, {"seconds": 1})))
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["lane"], "suite")
            os.mkdir(os.path.join(tmp, "dir-in-the-way"))
            self.assertFalse(helper.write_line(os.path.join(tmp, "dir-in-the-way"), helper.receipt_line("run", "pass", 0, {})))


if __name__ == "__main__":
    unittest.main()
