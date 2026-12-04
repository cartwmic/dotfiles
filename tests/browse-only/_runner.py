"""Shared runner for the browse-only core tests: the real hook CLI as a subprocess.

Every test file here runs python3 -I browse_only_hook.py --harness <name> with a scratch HOME
and XDG_STATE_HOME, so nothing under the real home is touched and the refusal log lands in the
scratch state dir. cases.json is the shared conformance data (a JSON list of
{"name", "tool_name", "tool_input", "expect": "refuse"|"allow", "rule"} entries that every
adapter test replays); "rule" names the rule-table row the case exercises. Cases that need a
file on disk (script files the guard reads through read_text) are not in cases.json: the test
files here create those in the scratch home, because an adapter test cannot.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "dot_local/share/agent-harness/hooks/browse_only_hook.py"
CORE = ROOT / "dot_local/share/agent-harness/hooks/browse_only.py"
CASES = ROOT / "tests/browse-only/cases.json"


def cases(rule=None, expect=None):
    """The shared cases, optionally filtered by rule-table row and/or expectation."""
    out = json.loads(CASES.read_text())
    if rule:
        out = [c for c in out if c.get("rule") == rule]
    if expect:
        out = [c for c in out if c.get("expect") == expect]
    return out


class HookCase(unittest.TestCase):
    """A test that drives the real hook CLI with a scratch HOME and XDG_STATE_HOME."""

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="browse-only-test-"))
        self.home = self._tmp / "home"
        self.home.mkdir()
        self.state = self._tmp / "state"
        self.state.mkdir()

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def run_hook(self, payload, harness="claude", hook=None, cwd=None):
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.state))
        return subprocess.run([sys.executable, "-I", str(hook or HOOK), "--harness", harness],
                              input=json.dumps(payload), capture_output=True, text=True,
                              timeout=60, env=env, cwd=str(cwd) if cwd else None)

    def run_command(self, command, harness="claude", tool="Bash", cwd=None):
        return self.run_hook({"tool_name": tool, "tool_input": {"command": command}},
                             harness=harness, cwd=cwd)

    def assert_refused(self, result, name="case"):
        self.assertEqual(result.returncode, 2,
                         "%s: expected refusal, got exit %s (stderr: %r)" % (name, result.returncode, result.stderr))
        self.assertIn("Browse", result.stderr, name)

    def assert_allowed(self, result, name="case"):
        self.assertEqual(result.returncode, 0,
                         "%s: expected allow, got exit %s (stderr: %r)" % (name, result.returncode, result.stderr))

    def check_case(self, case, harness="claude"):
        result = self.run_hook({"tool_name": case["tool_name"], "tool_input": case["tool_input"]},
                               harness=harness)
        if case["expect"] == "refuse":
            self.assert_refused(result, case["name"])
        else:
            self.assert_allowed(result, case["name"])

    def log_lines(self):
        path = self.state / "agent-harness" / "browse-only.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def write_script(home, name, text):
    """A script file in the scratch home, for the read_text cases; returns its path."""
    path = Path(home) / name
    path.write_text(text)
    return str(path)
