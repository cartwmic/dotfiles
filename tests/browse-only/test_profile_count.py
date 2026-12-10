"""The one exact allow (Michael's ask #1528): the read-only file count and byte size of the agent Chrome profile folder, run by the lead before and
after an apply. The hook allows the whole command, after trimming outer whitespace, and logs each use as outcome "allowed". Every near miss refuses
(its cases are in cases.json). Runs the real hook file in a scratch HOME, and never reads the profile. The pure core's decide() takes the same
exact allow, so a caller that goes to the core directly gets the same answer as the hook."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _runner import CORE

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "dot_local/share/agent-harness/hooks/browse_only_hook.py"
COMMAND = ("find ~/.local/share/agent-chrome-profile -type f | wc -l && "
           "du -sb ~/.local/share/agent-chrome-profile")


class ProfileCountAllowTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.home)], check=False))

    def run_hook(self, command):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home / ".local/state"))
        return subprocess.run([sys.executable, "-I", str(HOOK), "--harness", "claude"], input=payload, env=env,
                              capture_output=True, text=True, timeout=60)

    def log_rows(self):
        path = self.home / ".local/state/agent-harness/browse-only.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_the_exact_command_is_allowed_and_logged_as_allowed(self):
        result = self.run_hook(COMMAND)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.log_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["rule"], "profile-count-allow")
        self.assertEqual(rows[0]["outcome"], "allowed")
        self.assertEqual(rows[0]["harness"], "claude")
        self.assertEqual(rows[0]["fragment"], COMMAND)

    def test_outer_whitespace_is_trimmed_and_the_command_is_still_exact(self):
        result = self.run_hook("  " + COMMAND + "\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log_rows()[-1]["outcome"], "allowed")

    def test_a_near_miss_is_refused_and_logged_as_refused(self):
        result = self.run_hook(COMMAND + "; cat ~/.local/share/agent-chrome-profile/Default/Cookies")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.log_rows()[-1]["outcome"], "refused")
        self.assertEqual(self.log_rows()[-1]["rule"], "profile-copy")

    def test_the_refusal_text_names_no_retired_helper(self):
        result = self.run_hook("cat ~/.local/share/agent-chrome-profile/Default/Cookies")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("agent-chrome", result.stderr)
        self.assertNotIn("agent-login", result.stderr)


def load_core():
    spec = importlib.util.spec_from_file_location("browse_only_core", CORE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProfileCountCoreTest(unittest.TestCase):
    """decide() is the rule table the hook calls. It must allow the same exact command, and refuse the same near misses."""

    def setUp(self):
        self.core = load_core()
        self.home = "/tmp/browse-only-profile-count-home"   # decide() only expands ~ against this; it reads no file

    def decide(self, tool_name, command):
        return self.core.decide(tool_name, {"command": command}, lambda path: None, self.home)

    def test_the_core_constant_is_the_exact_command(self):
        self.assertEqual(self.core.PROFILE_COUNT_COMMAND, COMMAND)

    def test_the_exact_command_is_allowed_by_the_core(self):
        self.assertIsNone(self.decide("Bash", COMMAND))

    def test_outer_whitespace_is_trimmed_in_the_core_too(self):
        self.assertIsNone(self.decide("Bash", "  " + COMMAND + "\n"))

    def test_a_near_miss_is_refused_by_the_core(self):
        refusal = self.decide("Bash", COMMAND + "; cat ~/.local/share/agent-chrome-profile/Default/Cookies")
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal[0], "profile-copy")

    def test_the_exact_command_under_monitor_is_refused_by_the_core(self):
        refusal = self.decide("Monitor", COMMAND)
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal[0], "profile-copy")


if __name__ == "__main__":
    unittest.main()
