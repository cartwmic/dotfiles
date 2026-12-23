"""c9: every refusal writes one JSON line to <state>/agent-harness/browse-only.log with UTC
time, harness, tool name, rule id and a short matched fragment; no full command and no secret.
An allow writes nothing. A guard crash lets the call through (exit 0) and writes an error line.
The CLI contract the adapters rely on: exit 2 means a refusal and nothing else - a bogus flag,
an unknown --harness value or a missing --harness never exits 2 (fail open)."""
import json
import shutil
import unittest
from datetime import datetime

from _runner import CORE, HOOK, HookCase


class LogCases(HookCase):

    def test_a_refusal_writes_one_well_formed_line(self):
        result = self.run_command('open -a "Google Chrome" /tmp/SECRET-TOKEN-123.txt')
        self.assert_refused(result)
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(line["harness"], "claude")
        self.assertEqual(line["tool"], "Bash")
        self.assertEqual(line["rule"], "launch")
        self.assertEqual(line["outcome"], "refused")
        self.assertLessEqual(len(line["fragment"]), 80)
        self.assertTrue(line["fragment"])
        ts = datetime.fromisoformat(line["ts"])
        self.assertIsNotNone(ts.utcoffset)
        self.assertNotIn("SECRET-TOKEN-123", json.dumps(line), "the log holds command text")

    def test_an_allow_writes_nothing(self):
        self.assert_allowed(self.run_command("browse status"))
        self.assertEqual(self.log_lines(), [])

    def test_lines_count_per_rule_id(self):
        self.assert_refused(self.run_command("open https://example.com"))
        self.assert_refused(self.run_command("npx playwright test"))
        self.assert_refused(self.run_command("curl http://127.0.0.1:9333/json/version"))
        counts = {}
        for line in self.log_lines():
            counts[line["rule"]] = counts.get(line["rule"], 0) + 1
        self.assertEqual(counts, {"launch": 1, "automation": 1, "debug-port": 1})

    def test_the_harness_value_is_logged_as_given(self):
        self.assert_refused(self.run_command("open https://example.com", harness="nonsense"))
        self.assertEqual(self.log_lines()[0]["harness"], "nonsense")

    def test_a_core_that_cannot_be_imported_fails_open_with_an_error_line(self):
        deployed = self.home / ".local/share/agent-harness/hooks"
        deployed.mkdir(parents=True)
        shutil.copy(HOOK, deployed / HOOK.name)
        shutil.copy(HOOK.with_name("check_files.py"), deployed / "check_files.py")
        (deployed / CORE.name).write_text("raise RuntimeError('boom')\n")
        result = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "browse status"}},
                               hook=deployed / HOOK.name)
        self.assert_allowed(result, "broken core fails open")
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["outcome"], "error")

    def test_a_core_that_raises_inside_decide_fails_open_with_an_error_line(self):
        deployed = self.home / ".local/share/agent-harness/hooks"
        deployed.mkdir(parents=True)
        shutil.copy(HOOK, deployed / HOOK.name)
        shutil.copy(HOOK.with_name("check_files.py"), deployed / "check_files.py")
        (deployed / CORE.name).write_text(
            "def is_profile_count(*args, **kwargs):\n    return False\n\n"
            "def decide(*args, **kwargs):\n    raise RuntimeError('x')\n")
        result = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "open https://example.com"}},
                               hook=deployed / HOOK.name)
        self.assert_allowed(result, "raising decide fails open")
        self.assertEqual(self.log_lines()[0]["outcome"], "error")
        self.assertEqual(self.log_lines()[0]["fragment"], "RuntimeError")

    def test_bogus_flag_directly(self):
        import os, subprocess, sys
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.state))
        r = subprocess.run([sys.executable, "-I", str(HOOK), "--bogus", "--harness", "claude"],
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "browse status"}}),
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, "a bogus flag must not exit 2")

    def test_unknown_harness_value_never_exits_2_on_an_allow(self):
        import os, subprocess, sys
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.state))
        r = subprocess.run([sys.executable, "-I", str(HOOK), "--harness", "nonsense"],
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "browse status"}}),
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0)

    def test_missing_harness_flag_never_exits_2_on_an_allow(self):
        import os, subprocess, sys
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.state))
        r = subprocess.run([sys.executable, "-I", str(HOOK)],
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "browse status"}}),
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0)

    def test_garbage_stdin_fails_open_with_an_error_line(self):
        import os, subprocess, sys
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.state))
        r = subprocess.run([sys.executable, "-I", str(HOOK), "--harness", "claude"],
                           input="not json at all", capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, "garbage stdin must not exit 2")
        self.assertEqual(self.log_lines()[0]["outcome"], "error")
        self.assertEqual(self.log_lines()[0]["fragment"], "JSONDecodeError")


if __name__ == "__main__":
    unittest.main()
