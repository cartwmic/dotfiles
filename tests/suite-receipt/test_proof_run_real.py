#!/usr/bin/env python3
"""Thin real-caller tests for the proof runner: the real runner as a real subprocess, real pipes, real files and real signals. No mocks, no sleeps.

    python3 tests/suite-receipt/test_proof_run_real.py
"""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import select
import signal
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
LOUD_BOUND = 60   # a safety bound only: every wait below is on a pipe or a signal, never on the clock


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


receipt = load("proof_receipt_real", KERNEL / "proof_receipt.py")
helper = load("suite_receipt_real", REPO / "dot_local/bin/executable_suite-receipt")
BLOCK_ON_STDIN = "import sys; sys.stdout.write('OBL-SKIPS 0\\n'); sys.stdout.flush(); sys.stdin.read()"
# Each CMD below writes its own pids to a file or a FIFO before it blocks on stdin, so the test knows them without waiting on the clock.
GROUP_CMD = r"""
import os, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"])
with open(sys.argv[1], "w") as f:
    f.write("%d %d %d" % (os.getpid(), os.getpgid(0), child.pid))
print("OBL-SKIPS 0", flush=True)
sys.stdin.read()
"""
GRANDCHILD_CMD = r"""
import os, subprocess, sys
grand = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], start_new_session=True)
with open(sys.argv[1], "w") as f:
    f.write("%d %d" % (os.getpid(), grand.pid))
print("OBL-SKIPS 0", flush=True)
sys.stdin.read()
"""
STOP_CMD = r"""
import os, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"])
fd = os.open(sys.argv[1], os.O_WRONLY)
os.write(fd, ("%d %d %d %s\n" % (os.getpid(), os.getpgid(0), child.pid, os.environ["HOME"])).encode())
sys.stdin.read()
"""


def last_receipt(stdout):
    line = stdout.rstrip(b"\n").rsplit(b"\n", 1)[-1]
    return json.loads(line[len(b"OBL-RECEIPT "):].decode())


def runner_argv(extra, cmd):
    return [sys.executable, "-I", str(RUNNER), "--skip-parser", "declared", "--nonce", "n", *extra, "--", *cmd]


def gone(pid):
    """True once the process has exited: its pid is gone, or it is a zombie that its parent has not reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state == "Z"


def kill_pid(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def read_line(fd):
    """One line from a FIFO that a command writes to. The select is the only wait, and it has a loud bound."""
    data = b""
    while b"\n" not in data:
        ready, _, _ = select.select([fd], [], [], LOUD_BOUND)
        if not ready:
            raise AssertionError("the command never signalled")
        chunk = os.read(fd, 4096)
        if not chunk:
            raise AssertionError("the signal pipe closed before the command signalled")
        data += chunk
    return data.split(b"\n", 1)[0].decode()


class Deadline(unittest.TestCase):
    def test_a_run_past_its_deadline_is_killed_and_its_receipt_says_deadline(self):
        # The child blocks reading a pipe whose write end this test keeps open and never writes to.
        read_end, write_end = os.pipe()
        try:
            cmd = [sys.executable, "-c", BLOCK_ON_STDIN]
            done = subprocess.run(runner_argv(["--deadline-s", "1"], cmd), stdin=read_end, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  timeout=LOUD_BOUND)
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

    def test_the_deadline_kills_the_whole_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "pids")
            read_end, write_end = os.pipe()
            try:
                cmd = [sys.executable, "-c", GROUP_CMD, pidfile]
                done = subprocess.run(runner_argv(["--deadline-s", "1"], cmd), stdin=read_end, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      timeout=LOUD_BOUND)
            finally:
                os.close(read_end)
                os.close(write_end)
            pid, pgid, child = (int(x) for x in Path(pidfile).read_text().split())
        self.addCleanup(kill_pid, child)
        rec = last_receipt(done.stdout)
        self.assertIn("deadline", rec["reasons"])
        self.assertEqual(pgid, pid)   # the runner started the child in its own session, so it leads its group
        self.assertTrue(gone(pid))
        self.assertTrue(gone(child))

    def test_a_grandchild_that_holds_the_output_is_bounded_by_the_drain_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "pids")
            read_end, write_end = os.pipe()
            try:
                cmd = [sys.executable, "-c", GRANDCHILD_CMD, pidfile]
                done = subprocess.run(runner_argv(["--deadline-s", "1"], cmd), stdin=read_end, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      timeout=LOUD_BOUND)
            finally:
                os.close(read_end)
                os.close(write_end)
            pid, grand = (int(x) for x in Path(pidfile).read_text().split())
        self.addCleanup(kill_pid, grand)   # it left the group with its own session, so only the test can end it
        rec = last_receipt(done.stdout)
        self.assertIn("deadline", rec["reasons"])
        self.assertIn("drain-timeout", rec["reasons"])
        self.assertTrue(gone(pid))
        self.assertFalse(rec["ok"])


class StopSignal(unittest.TestCase):
    def test_sigterm_kills_the_group_removes_home_and_records_signal_15(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "signal.fifo")
            os.mkfifo(fifo)
            ready = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)   # open first, so the command's write never blocks
            read_end, write_end = os.pipe()
            proc, pids = None, []
            try:
                proc = subprocess.Popen(runner_argv([], [sys.executable, "-c", STOP_CMD, fifo]), stdin=read_end,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                os.close(read_end)
                pid, pgid, child, home = read_line(ready).split(" ", 3)
                pids = [int(pid), int(child)]
                proc.send_signal(signal.SIGTERM)
                out, _ = proc.communicate(timeout=LOUD_BOUND)
            finally:
                os.close(ready)
                os.close(write_end)
                for p in pids:
                    kill_pid(p)
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()
        rec = last_receipt(out)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(rec["ok"])
        self.assertIn("signal-15", rec["reasons"])
        self.assertEqual(int(pgid), int(pid))
        self.assertTrue(gone(int(pid)))
        self.assertTrue(gone(int(child)))
        self.assertTrue(rec["home_removed"])
        self.assertFalse(os.path.exists(home))


class OffSwitch(unittest.TestCase):
    def run_runner(self, extra_args=(), env_off=False):
        env = dict(os.environ)
        env.pop("SUITE_RECEIPT_DEADLINE_OFF", None)
        if env_off:
            env["SUITE_RECEIPT_DEADLINE_OFF"] = "1"
        cmd = ["sh", "-c", "echo OBL-SKIPS 0"]
        done = subprocess.run(runner_argv(extra_args, cmd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=LOUD_BOUND)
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
