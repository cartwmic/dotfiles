"""The shims that run a script in the coordinator checkout refuse through agent-refuse: the message and exit code stay, and the refusal leaves one line in the guard log.

Each run has a scratch HOME, an empty COORDINATOR_REPO and a PATH made of a folder that holds only agent-refuse, then the system's. Nothing reaches the real log.

    python3 tests/refusal-log/test_shims.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "dot_local/bin"
REFUSE = BIN / "executable_agent-refuse"
SHIMS = {  # command: arguments that reach the script lookup (pr-body-check: a form that is not the merge form)
    "pr-body-check": ("cartwmic/coordinator", "5", "--skip-intent-review"),
    "pr-record": ("path", "coordinator#5"),
    "claims": ("expand", "-"),
    "intent-review-check": ("cartwmic/coordinator", "5"),
}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="refusal-shims-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        if REFUSE.exists():  # absent on the code before this change: the shims then print their own message
            (self.bin / "agent-refuse").symlink_to(REFUSE)
        self.home = self.dir / "home"
        (self.home / "checkout").mkdir(parents=True)
        self.log = self.dir / "guard.jsonl"

    def run_shim(self, name, *args):
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "COORDINATOR_REPO": str(self.home / "checkout"), "AGENT_HARNESS_GUARD_LOG": str(self.log)}
        script = BIN / ("executable_" + name)
        if not script.exists():
            tmpl = BIN / ("executable_" + name + ".tmpl")
            if tmpl.exists():
                rendered = self.dir / ("rendered_" + name)
                out = subprocess.run(
                    ["chezmoi", "execute-template", "--override-data", json.dumps({"profile": "axon-work-computer"})],
                    input=tmpl.read_text(encoding="utf-8"),
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                )
                rendered.write_text(out.stdout, encoding="utf-8")
                script = rendered
        return subprocess.run(["sh", str(script), *args], env=env, capture_output=True, text=True, timeout=60)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []


class MissingScript(Base):
    def test_message_and_exit_code_unchanged(self):
        for name, args in SHIMS.items():
            result = self.run_shim(name, *args)
            self.assertEqual(result.returncode, 2, name)
            self.assertRegex(result.stderr, r"^%s: %s/checkout/\S+ is missing: pull ~/git/coordinator \(the (command|check) ships there; on the work profile, "
                                            r"the coordinator checkout named in ~/.local/share/agent-harness/coordinator-instance\) and run again\n$" % (name, self.home), name)

    def test_missing_script_is_refused_and_logged(self):
        for name, args in SHIMS.items():
            self.log.unlink(missing_ok=True)
            result = self.run_shim(name, *args)
            self.assertEqual(result.returncode, 2, name)
            (record,) = self.lines()
            self.assertEqual((record["action"], record["tool"], record["rule"], record["exit"]), ("refuse", name, "script-missing", 2), name)
            self.assertIn("is missing: pull ~/git/coordinator", record["reason"])

    def test_pr_body_check_without_public_text_check_is_logged(self):
        result = self.run_shim("pr-body-check", "cartwmic/coordinator", "5")  # the merge form reads the PR's text first
        self.assertEqual(result.returncode, 127)
        self.assertIn("pr-body-check: public-text-check is not on PATH (it ships with the dotfiles): apply them", result.stderr)
        (record,) = self.lines()
        self.assertEqual((record["tool"], record["rule"], record["exit"]), ("pr-body-check", "helper-missing", 127))


if __name__ == "__main__":
    unittest.main()
