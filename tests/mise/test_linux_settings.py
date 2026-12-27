"""The Linux-only mise settings (dot_config/mise/conf.d/linux.toml, deployed as it is): mise removes the versions an update replaced, except Node's and
Python's, and the tools these dotfiles install another way stay disabled.

Run: python3 tests/mise/test_linux_settings.py -v
"""
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "dot_config/mise/conf.d/linux.toml"
MACOS_SOURCE = ROOT / "dot_config/mise/conf.d/macos.toml"


class LinuxSettingsTest(unittest.TestCase):
    def test_replaced_versions_are_removed_except_node_and_python(self):
        self.assertEqual(tomllib.loads(SOURCE.read_text()),
                         {"settings": {"disable_tools": ["pi", "rust"], "upgrade": {"auto_prune": True}, "prune": {"exclude": ["node", "python"]}}})

    def test_macos_settings_use_npm_package_manager(self):
        self.assertEqual(tomllib.loads(MACOS_SOURCE.read_text()),
                         {"settings": {"npm": {"package_manager": "npm"}}})
        bootstrap = (ROOT / "run_onchange_after_10_mise_bootstrap.sh.tmpl").read_text()
        self.assertIn('include "dot_config/mise/conf.d/macos.toml" | sha256sum', bootstrap)


if __name__ == "__main__":
    unittest.main()
