"""Shared runner for the browse-only core tests: the real hook CLI as a subprocess.

Every test file here runs python3 -I browse_only_hook.py --harness <name> with a scratch HOME
and XDG_STATE_HOME, so nothing under the real home is touched and the refusal log lands in the
scratch state dir. cases.json is the shared conformance data (a JSON list of
{"name", "tool_name", "tool_input", "expect": "refuse"|"allow", "rule"} entries that every
adapter test replays); "rule" names the rule-table row the case exercises, and "profile", when
set, the one profile the case is for. Cases that need a
file on disk (script files the guard reads through read_text) are not in cases.json: the test
files here create those in the scratch home, because an adapter test cannot.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import hooks_render  # noqa: E402  (browse_only.py is a template)
import old_suite  # noqa: E402

WORK = "axon-work-computer"
HOOK = hooks_render.hooks_dir("personal") / "browse_only_hook.py"
CORE = HOOK.with_name("browse_only.py")
CASES = ROOT / "tests/browse-only/cases.json"

_HOOK_MODS = {}
_CONTRACT_RAN = False


def hook_of(profile):
    return hooks_render.hooks_dir(profile) / HOOK.name


def _load_hook(profile):
    if profile not in _HOOK_MODS:
        spec = importlib.util.spec_from_file_location("_browse_only_hook_inproc", hook_of(profile))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _HOOK_MODS[profile] = mod
    return _HOOK_MODS[profile]


def run_hook_inproc(raw_input, harness="claude", home=None, state=None, cwd=None, profile="personal"):
    """Run browse_only_hook.main in-process with isolated stdin/stdout/stderr, HOME, XDG_STATE_HOME, and optional cwd."""
    mod = _load_hook(profile)
    old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
    old_home = os.environ.get("HOME")
    old_state = os.environ.get("XDG_STATE_HOME")
    old_cwd = os.getcwd() if cwd else None
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        sys.stdin = io.StringIO(raw_input)
        sys.stdout = out_buf
        sys.stderr = err_buf
        if home is not None:
            os.environ["HOME"] = str(home)
        if state is not None:
            os.environ["XDG_STATE_HOME"] = str(state)
        if cwd:
            os.chdir(str(cwd))
        try:
            rc = mod.main(["--harness", harness])
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
        return subprocess.CompletedProcess([str(HOOK), "--harness", harness], int(rc or 0), out_buf.getvalue(), err_buf.getvalue())
    finally:
        if old_cwd is not None:
            os.chdir(old_cwd)
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        if old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = old_state
        sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err


def cases(rule=None, expect=None, profile="personal"):
    """The shared cases of a profile, optionally filtered by rule-table row and/or expectation. A case with a "profile" is only for that one."""
    out = [c for c in json.loads(CASES.read_text()) if c.get("profile", profile) == profile]
    if rule:
        out = [c for c in out if c.get("rule") == rule]
    if expect:
        out = [c for c in out if c.get("expect") == expect]
    return out


class HookCase(unittest.TestCase):
    """A test that drives the real hook CLI of a profile with a scratch HOME and XDG_STATE_HOME."""
    profile = "personal"

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="browse-only-test-"))
        self.home = self._tmp / "home"
        self.home.mkdir()
        self.state = self._tmp / "state"
        self.state.mkdir()

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def run_hook(self, payload, harness="claude", hook=None, cwd=None):
        global _CONTRACT_RAN
        raw = json.dumps(payload)
        if old_suite.OLD or hook is not None or not _CONTRACT_RAN:
            if hook is None:
                _CONTRACT_RAN = True
            env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.state))
            return subprocess.run([sys.executable, "-I", str(hook or hook_of(self.profile)), "--harness", harness],
                                  input=raw, capture_output=True, text=True,
                                  timeout=60, env=env, cwd=str(cwd) if cwd else None)
        return run_hook_inproc(raw, harness=harness, home=self.home, state=self.state, cwd=cwd, profile=self.profile)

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
