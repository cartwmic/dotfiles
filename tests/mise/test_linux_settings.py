"""The Linux-only mise settings (dot_config/mise/conf.d/linux.toml, deployed as it is): mise removes the versions an update replaced, except Node's and
Python's, and the tools these dotfiles install another way stay disabled.

Run: python3 tests/mise/test_linux_settings.py -v
"""
import tomllib
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "dot_config/mise/conf.d/linux.toml"


class LinuxSettingsTest(unittest.TestCase):
    def test_replaced_versions_are_removed_except_node_and_python(self):
        self.assertEqual(tomllib.loads(SOURCE.read_text()),
                         {"settings": {"disable_tools": ["pi", "rust"], "upgrade": {"auto_prune": True}, "prune": {"exclude": ["node", "python"]}}})


if __name__ == "__main__":
    unittest.main()
