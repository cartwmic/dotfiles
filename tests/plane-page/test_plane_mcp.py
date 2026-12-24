"""plane-mcp (dot_local/bin/executable_plane-mcp): the launcher runs the pinned Plane MCP server with the key in its environment only.

The real script runs with a stand-in for the 1Password helper and for uvx, so no network, no 1Password and no download happen. The stand-in uvx writes
what it was started with to a file; the key must be there in the environment and nowhere in the arguments, the output or stderr.
Run directly: python3 tests/plane-page/test_plane_mcp.py
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

LAUNCHER = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_plane-mcp"
KEY = "plane_api_test_key_123"
REF = "op://developer/Plane API token/credential"


class PlaneMcpLauncher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.seen = Path(self.tmp.name) / "seen.json"

    def stub(self, name, body):
        path = Path(self.tmp.name) / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def path(self):   # PATH with agent-refuse first, as on a machine where chezmoi has applied dot_local/bin: the launcher refuses through it
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir(exist_ok=True)
        if not (bin_dir / "agent-refuse").exists():
            (bin_dir / "agent-refuse").symlink_to(LAUNCHER.parent / "executable_agent-refuse")
        return "%s:%s" % (bin_dir, os.environ["PATH"])

    def run_launcher(self, helper_body, uvx_missing=False):
        helper = self.stub("helper.sh", helper_body)
        uvx = self.stub("uvx", """exec python3 -I -c 'import json, os, sys
names = ("PLANE_API_KEY", "PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG")
json.dump({"argv": sys.argv[2:], "env": {k: os.environ[k] for k in names if k in os.environ}}, open(sys.argv[1], "w"))' "%s" "$@"
""" % self.seen)
        env = {"PATH": self.path(), "HOME": self.tmp.name, "PLANE_MCP_OP_HELPER": helper, "PLANE_MCP_UVX": "/nonexistent/uvx" if uvx_missing else uvx}
        return subprocess.run(["sh", str(LAUNCHER)], capture_output=True, text=True, timeout=30, env=env)

    def test_starts_the_pinned_server_in_stdio_mode_with_the_key_in_the_environment_only(self):
        done = self.run_launcher('[ "$1" = "%s" ] && printf "%s"\n' % (REF, KEY))
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = json.loads(self.seen.read_text())
        self.assertRegex(seen["argv"][1], r"^plane-mcp-server==\d+\.\d+\.\d+$", "the server version is pinned")
        self.assertEqual(seen["argv"][:1] + seen["argv"][2:], ["--from", "python", "-I", self.tmp.name + "/.local/share/plane-mcp/done_rule.py"])
        self.assertEqual(seen["env"], {"PLANE_API_KEY": KEY, "PLANE_BASE_URL": "https://plane.internal.cartwmic.com", "PLANE_WORKSPACE_SLUG": "personal"})
        self.assertNotIn(KEY, done.stdout + done.stderr + " ".join(seen["argv"]))

    def test_a_failed_or_empty_key_read_refuses_to_start_the_server(self):
        for body in ("exit 69\n", 'printf ""\n'):
            with self.subTest(helper=body.strip()):
                done = self.run_launcher(body)
                self.assertEqual(done.returncode, 1)
                self.assertIn("could not read the Plane API key", done.stderr)
                self.assertFalse(self.seen.exists(), "the server must not start without a key")

    def test_a_missing_uvx_is_named_and_nothing_starts(self):
        done = self.run_launcher('printf "%s"\n' % KEY, uvx_missing=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("uvx is not installed", done.stderr)
        self.assertNotIn(KEY, done.stdout + done.stderr)

    def log_rows(self):
        path = Path(self.tmp.name) / ".local/state/agent-harness/plane-mcp.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_every_run_appends_one_json_line_and_never_the_key(self):
        cases = (("launch", "success", 'printf "%s"\n' % KEY, False, {"event": "launch"}),
                 ("helper-failed", "refused", "exit 69\n", False, {"event": "refused", "reason": "helper-failed", "exit": 69}),
                 ("empty-key", "refused", 'printf ""\n', False, {"event": "refused", "reason": "empty-key"}),
                 ("uvx-missing", "refused", 'printf "%s"\n' % KEY, True, {"event": "refused", "reason": "uvx-missing"}))
        for name, _, body, uvx_missing, want in cases:
            with self.subTest(case=name):
                self.tmp.cleanup()
                self.tmp = tempfile.TemporaryDirectory()
                self.addCleanup(self.tmp.cleanup)
                self.seen = Path(self.tmp.name) / "seen.json"
                done = self.run_launcher(body, uvx_missing=uvx_missing)
                rows = self.log_rows()
                self.assertEqual(len(rows), 1, done.stderr)
                self.assertEqual({k: rows[0].get(k) for k in want}, want)
                self.assertEqual(rows[0]["script"], "plane-mcp")
                self.assertRegex(rows[0]["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertNotIn(KEY, (Path(self.tmp.name) / ".local/state/agent-harness/plane-mcp.jsonl").read_text())

    def test_an_unwritable_state_folder_changes_nothing(self):
        state = Path(self.tmp.name) / "blocked"
        state.write_text("a file where the folder should be")
        env = {"PATH": self.path(), "HOME": self.tmp.name, "XDG_STATE_HOME": str(state), "PLANE_MCP_OP_HELPER": self.stub("h.sh", "exit 1\n"), "PLANE_MCP_UVX": "/nonexistent/uvx"}
        done = subprocess.run(["sh", str(LAUNCHER)], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("uvx is not installed", done.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
