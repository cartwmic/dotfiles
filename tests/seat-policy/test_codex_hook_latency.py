"""Codex hook latency, reported and not gated (AGENT-41 run 4): one cold and 50 warm runs of each Codex hook command, through its real
wrapper, on a scratch file in a scratch installed layout.

Every sample must give the intended answer: a silent allow (exit 0, no output). A fast failure, such as a refusal or a crash that prints
a deny, fails the test on that sample, so it is never counted as fast. Nothing here fails on a slow time. The 100 ms host check in
tests/seat-guard/test_seat_guard.py is separate and is not run here.

    python3 tests/seat-policy/test_codex_hook_latency.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SHARE = REPO / "dot_local/share/agent-harness"
TEMPLATES = REPO / ".chezmoitemplates"
GUARD_CMD = (TEMPLATES / "codex_seat_guard_command").read_text(encoding="utf-8").replace("{{ .seat }}", "lead")
ADAPTER_CMD = (TEMPLATES / "codex_adapter_gate_command").read_text(encoding="utf-8")
PROTECT_CMD = (TEMPLATES / "codex_protect_command").read_text(encoding="utf-8")
SAMPLES = 51  # one cold run, then 50 warm runs


class CodexHookLatency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        share = self.home / ".local/share/agent-harness"
        for part in ("seats", "hooks"):
            shutil.copytree(SHARE / part, share / part, ignore=shutil.ignore_patterns("__pycache__"))
        (self.home / ".local/bin").mkdir(parents=True)
        adapter = self.home / ".local/bin/codex-hook-adapter"
        shutil.copyfile(REPO / "dot_local/bin/executable_codex-hook-adapter", adapter)
        os.chmod(adapter, 0o755)
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        (self.workspace / "scratch.txt").write_text("scratch\n", encoding="utf-8")
        self.log = self.root / "guard.jsonl"
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SEAT_GUARD_LOG": str(self.log),
                    "COORDINATOR_SEAT": "lead", "T3_SEAT": "lead"}

    def payload(self, tool_name, tool_input):
        return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input,
                           "cwd": str(self.workspace)})

    def one_run(self, label, command, body, i):
        """One timed run. It must be a silent allow, or the test fails on that sample. timeout=120 is the per-run safety deadline: a run that
        does not finish raises TimeoutExpired and fails the test. Returns the run's time in ms."""
        start = time.monotonic()
        proc = subprocess.run(["/bin/sh", "-c", command], input=body, capture_output=True, text=True, timeout=120, env=self.env)
        elapsed = (time.monotonic() - start) * 1000
        self.assertEqual((proc.returncode, proc.stdout), (0, ""),
                         "%s sample %d is not a silent allow: %s" % (label, i, proc.stderr[-300:]))
        return elapsed

    def timed(self, label, command, body):
        """Times SAMPLES runs. Each run must be a silent allow, or the test fails on that sample. Prints the cold and warm numbers."""
        times = []
        for i in range(SAMPLES):
            times.append(self.one_run(label, command, body, i))
        cold, warm = times[0], sorted(times[1:])
        print("latency %s: cold %.1f ms; 50 warm, p50 %.1f p95 %.1f max %.1f ms; every sample a silent allow"
              % (label, cold, warm[25], warm[47], warm[-1]), flush=True)
        return cold, warm

    def test_the_guard_wrapper_is_timed_on_intended_allows(self):
        body = self.payload("Read", {"file_path": str(self.workspace / "scratch.txt")})
        self.timed("guard", GUARD_CMD, body)
        records = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        allowed = [r for r in records if r.get("outcome") == "allow"]
        self.assertEqual(len(allowed), SAMPLES, "every guard sample is logged as an allow")

    def test_the_adapter_wrapper_is_timed_on_intended_allows(self):
        self.timed("adapter", ADAPTER_CMD, self.payload("Bash", {"command": "echo hi"}))

    def test_the_protect_wrapper_is_timed_on_intended_allows(self):
        self.timed("protect", PROTECT_CMD, self.payload("Bash", {"command": "ls %s" % self.workspace}))


if __name__ == "__main__":
    unittest.main()
