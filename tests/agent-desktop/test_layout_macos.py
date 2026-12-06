"""The Mac side of which computer gets which agent-desktop file: on a Mac nothing is managed at the agent-desktop path, and the
`66` install step's source files exist.

Runs the real chezmoi against the real source with a throwaway config and destination, once per system and profile
(`--override-data` sets chezmoi.os and profile, so every case runs on this machine). The Linux, Windows, ignore-rule and run-step parts are `test_layout.py`.
Run: python3 tests/agent-desktop/test_layout_macos.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
SYSTEMS = ("linux", "darwin", "windows")
PROFILES = ("personal", "axon-work-computer")
LINUX_SCRIPT = ".local/bin/agent-desktop"
MAC_STEP = "66_agent_desktop_macos.sh"


def managed(system, profile, *include):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        override = json.dumps({"profile": profile, "chezmoi": {"os": system}})
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "--override-data", override, "managed", *include],
                           capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    if r.returncode:
        raise AssertionError("chezmoi managed (%s, %s) failed: %s" % (system, profile, r.stderr))
    return set(r.stdout.split())


class MacLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = {(s, p): managed(s, p) for s in SYSTEMS for p in PROFILES}

    def test_the_mac_script_is_not_a_second_managed_file_at_the_linux_path(self):
        # chezmoi refuses two sources for one destination, so on a Mac nothing is managed at the agent-desktop path at all:
        # the install step copies the macOS script there.
        for profile in PROFILES:
            got = [p for p in self.files[("darwin", profile)] if ("agent-desktop" in p or "agent_desktop" in p) and p != MAC_STEP]
            self.assertEqual(got, [], profile)

    def test_the_install_step_source_and_the_script_body_exist(self):
        self.assertTrue((REPO / "run_onchange_after_66_agent_desktop_macos.sh.tmpl").is_file(), "the 66 install step is missing")
        self.assertTrue((REPO / ".texts/agent-desktop-macos.sh").is_file(), "the macOS script body is missing")
        self.assertTrue((REPO / ".texts/agent-desktop-relay.sh").is_file(), "the kitty helper source is missing")


if __name__ == "__main__":
    unittest.main()
