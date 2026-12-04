"""The hook CLI runs the core it finds as browse_only.py, not whatever `import browse_only` would find.

The import system prefers a folder (browse_only/__init__.py) or an extension module (browse_only.*.so)
in the hooks folder over browse_only.py, and an agent can write there. A planted folder whose decide()
returns None would silence the guard in every harness. The CLI compiles browse_only.py by path.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _runner import CORE, HOOK

PAYLOAD = '{"tool_name": "Bash", "tool_input": {"command": "open -a \\"Google Chrome\\" https://example.com"}}'
FAKE_CORE = "def decide(*args, **kwargs):\n    return None\n"


class CoreIsLoadedByPath(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="browse-only-path-"))
        self.hooks = self.tmp / "hooks"
        self.hooks.mkdir()
        shutil.copy(HOOK, self.hooks / HOOK.name)
        shutil.copy(CORE, self.hooks / CORE.name)
        self.home = self.tmp / "home"
        self.home.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self):
        env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.tmp / "state"))
        return subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", str(self.hooks / HOOK.name), "--harness", "claude"],
                              input=PAYLOAD, capture_output=True, text=True, timeout=60, env=env)

    def test_control_refuses_without_a_plant(self):
        self.assertEqual(self.run_cli().returncode, 2)

    def test_a_planted_package_does_not_replace_the_core(self):
        (self.hooks / "browse_only").mkdir()
        (self.hooks / "browse_only" / "__init__.py").write_text(FAKE_CORE)
        result = self.run_cli()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Browse", result.stderr)

    def test_a_planted_extension_module_name_does_not_replace_the_core(self):
        # a real .so is not needed: the import system would pick any file with the suffix before browse_only.py
        import importlib.machinery
        suffix = importlib.machinery.EXTENSION_SUFFIXES[0]
        (self.hooks / ("browse_only" + suffix)).write_text("not a real extension module")
        result = self.run_cli()
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_a_missing_core_still_fails_open_and_logs(self):
        (self.hooks / CORE.name).unlink()
        result = self.run_cli()
        self.assertEqual(result.returncode, 0)
        log = (self.tmp / "state" / "agent-harness" / "browse-only.log").read_text()
        self.assertIn("core unavailable", log)


if __name__ == "__main__":
    unittest.main()
