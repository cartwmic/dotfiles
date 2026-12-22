"""The Linux-only mise settings (dot_config/mise/conf.d/linux.toml.tmpl), rendered by the real chezmoi with a throwaway config and HOME: mise removes the
versions an update replaced, except Node's and Python's, and the tools these dotfiles install another way stay disabled.

Run: python3 tests/mise/test_linux_settings.py -v
"""
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "dot_config/mise/conf.d/linux.toml.tmpl"


class LinuxSettingsTest(unittest.TestCase):
    def settings(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: personal\n" + data)
            r = subprocess.run(["chezmoi", "--source", str(REPO), "--config", str(cfg), "--destination", tmp, "execute-template"],
                               input=SOURCE.read_text(), capture_output=True, text=True, env=dict(os.environ, HOME=tmp))
            self.assertEqual(r.returncode, 0, r.stderr)
            return tomllib.loads(r.stdout)["settings"]

    def test_replaced_versions_are_removed_except_node_and_python(self):
        for data, disabled in (("", ["pi", "rust", "lean-change"]), ("  agentKit:\n    enabled: false\n", ["pi", "rust"])):
            with self.subTest(data=data):
                self.assertEqual(self.settings(data), {"disable_tools": disabled, "upgrade": {"auto_prune": True}, "prune": {"exclude": ["node", "python"]}})


if __name__ == "__main__":
    unittest.main()
