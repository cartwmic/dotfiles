#!/usr/bin/env python3
"""Only omarchy gets the shared Plane copy: every other computer leaves its files out and keeps today's list, also when a setting file says "on".

    python3 tests/plane-shared/test_elsewhere.py -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "tests/support"), str(REPO / "tests/shx")]
import source_slice  # noqa: E402
import source_tree  # noqa: E402
from test_agent_access import WORK_DATA  # noqa: E402

FILES = {".local/bin/plane-shared", ".local/share/plane-shared", ".local/share/plane-shared/**", "95_plane_shared.sh"}
ELSEWHERE = {"the personal Mac": ({"profile": "personal"}, "darwin"), "another personal Linux computer": ({"profile": "personal"}, "linux"),
             "the cluster pod": ({"profile": "personal", "container": {"enabled": True}}, "linux"),
             "the work computer": ({"profile": "axon-work-computer", **WORK_DATA}, "darwin"), "the phone": ({"profile": "termux"}, "linux")}


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class Elsewhere(unittest.TestCase):
    def render(self, name, data, os_name, hostname="elsewhere"):
        text = (REPO / name).read_text()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / ".config/agent-harness").mkdir(parents=True)
            (home / ".config/agent-harness/plane-shared").write_text("on\n")
            (Path(tmp) / "c.yaml").write_text(json.dumps({"data": data}))
            done = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(Path(tmp) / "c.yaml"), "--config-format", "yaml", "--destination", str(home),
                                   "execute-template", "--override-data", json.dumps({"chezmoi": {"os": os_name, "hostname": hostname}})], input=text, capture_output=True, text=True,
                                  env=source_tree.chezmoi_env(home), timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def plane(self, data, os_name, hostname="elsewhere"):
        return json.loads(self.render("dot_local/share/agent-harness/canonical/mcp/servers.json.tmpl", data, os_name, hostname))["mcpServers"].get("plane")

    def test_every_other_computer_leaves_the_files_out_and_keeps_its_list(self):
        for name, (data, os_name) in ELSEWHERE.items():
            with self.subTest(name):
                self.assertLessEqual(FILES, set(self.render(".chezmoiignore", data, os_name).splitlines()))
                entry = self.plane(data, os_name)
                if name in ("the personal Mac", "another personal Linux computer"):
                    self.assertEqual(list(entry), ["command"])
                else:
                    self.assertIsNone(entry)

    def test_omarchy_has_them(self):
        self.assertFalse(FILES & set(self.render(".chezmoiignore", {"profile": "personal"}, "linux", "omarchy").splitlines()))
        self.assertEqual(self.plane({"profile": "personal"}, "linux", "omarchy"), {"type": "http", "url": "http://127.0.0.1:17713/mcp"})


if __name__ == "__main__":
    unittest.main()
