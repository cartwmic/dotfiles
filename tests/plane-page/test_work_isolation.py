"""Plane stays off the work machine and Termux (WORK-1): the work and termux profiles ignore plane-mcp and plane-item (and comment-sync, which names the personal shartifacts host) and render no `plane` MCP server, while personal gets them all.

Renders .chezmoiignore and the canonical MCP file with real chezmoi from a temporary .yaml config, the way tests/mcp-pins does.
Run directly: python3 tests/plane-page/test_work_isolation.py
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MCP_TMPL = ROOT / "dot_local/share/agent-harness/canonical/mcp/servers.json.tmpl"
IGNORE = ROOT / ".chezmoiignore"
PLANE_FILES =(".local/bin/plane-mcp", ".local/bin/plane-item", ".local/bin/comment-sync", ".local/share/agent-harness/hooks/pr_plane_key.py",
               ".local/share/agent-harness/hooks/comment_sync_gate.py", ".local/share/agent-harness/hooks/comment_sync_inject.py",
               ".local/bin/shartifact-publish", ".local/share/agent-harness/hooks/shartifact_vouch.py", ".local/share/agent-harness/hooks/shartifact_vouch_gate.py",
               ".local/share/agent-harness/hooks/comment_sync_adapter.py", ".vibe/hooks.toml", ".pi/agent/extensions/comment-sync")
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def render(path, profile, os_name):
    data = {"profile": profile, "chezmoi": {"os": os_name, "homeDir": "/home/test", "sourceDir": str(ROOT), "destDir": "/home/test"},
            **(WORK_DATA if profile == "axon-work-computer" else {})}
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("{}\n")
        done = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "--config-format", "yaml", "execute-template", "--override-data", json.dumps(data)],
                              input=path.read_text(), text=True, capture_output=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


def ignored(profile, os_name):
    return {line.strip() for line in render(IGNORE, profile, os_name).splitlines() if line.strip() and not line.startswith("#")}


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class WorkOneIsolation(unittest.TestCase):
    def test_work_profile_ignores_both_plane_files_and_renders_no_plane_server(self):
        for os_name in ("darwin", "linux"):
            with self.subTest(os=os_name):
                self.assertTrue(set(PLANE_FILES) <= ignored("axon-work-computer", os_name))
                text = render(MCP_TMPL, "axon-work-computer", os_name)
                self.assertNotIn("plane", json.loads(text)["mcpServers"])
                self.assertNotIn("plane", text.lower(), "no Plane host, path or key reference in the work render")

    def test_termux_profile_ignores_both_plane_files_and_renders_no_plane_server(self):
        self.assertTrue(set(PLANE_FILES) <= ignored("termux", "linux"))
        text = render(MCP_TMPL, "termux", "linux")
        self.assertNotIn("plane", text.lower(), "no Plane host, path or key reference in the Termux render")

    def test_personal_profile_keeps_the_files_and_renders_the_plane_server(self):
        for os_name in ("darwin", "linux"):
            with self.subTest(os=os_name):
                self.assertFalse(set(PLANE_FILES) & ignored("personal", os_name))
                self.assertEqual(json.loads(render(MCP_TMPL, "personal", os_name))["mcpServers"]["plane"], {"command": "/home/test/.local/bin/plane-mcp"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
