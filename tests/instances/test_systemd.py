"""Instances on Linux: what the run-after wrapper renders for each OS (the macOS tests are test_instances.py).

    python3 -m unittest discover -s tests/instances -v

The coordinator daemon's systemd unit, its PATH drop-in and the script that installed it are retired (test_retired_files.py asserts they
are gone from the source and that an apply removes their copies). What is left here is the wrapper's render: Linux still names the retired
script, which the apply skips with an INFO line, and the macOS render is what it was.
Nothing here reads or writes the real home or the real chezmoi state.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
WRAPPER = ROOT / "run_after_75_instances_reconcile.sh.tmpl"
HAVE_CHEZMOI = shutil.which("chezmoi") is not None


def render(template, data, home="/home/test", chezmoi_os="linux"):
    data = {**data, "chezmoi": {"os": chezmoi_os, "homeDir": home}}
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("{}\n")
        result = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(template.read_text(encoding="utf-8"))), "--config", str(config), "execute-template", "--override-data", json.dumps(data)],
            input=template.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=home),
        )
    assert result.returncode == 0, result.stderr
    return result.stdout


@unittest.skipUnless(HAVE_CHEZMOI, "chezmoi not installed")
class RenderTests(unittest.TestCase):
    def test_wrapper_runs_the_systemd_script_on_linux_and_the_launchd_one_elsewhere(self):
        data = {"profile": "personal", "instances": {"coordinator": {"enabled": True}}}
        linux = render(WRAPPER, data)
        self.assertIn('SCRIPT="$HOME/.local/user_scripts/instances_reconcile_systemd.sh"', linux)
        self.assertNotIn('instances_reconcile.sh"', linux)
        self.assertIn("export INSTANCES_COORDINATOR_ENABLED='true'", linux)
        self.assertIn("export INSTANCES_COORDINATOR_REPO='/home/test/git/coordinator'", linux)
        self.assertNotIn("RETRO", linux)
        mac = render(WRAPPER, data, home="/Users/test", chezmoi_os="darwin")
        self.assertIn('SCRIPT="$HOME/.local/user_scripts/instances_reconcile.sh"', mac)
        self.assertNotIn("systemd", mac)
        self.assertIn("export INSTANCES_COORDINATOR_REPO='/Volumes/Workshop/macbook/git/coordinator'", mac)

    def test_the_macos_wrapper_render_has_no_trace_of_linux(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile):
                text = render(WRAPPER, {"profile": profile}, home="/Users/test", chezmoi_os="darwin")
                self.assertTrue(text.startswith("#!/bin/sh\n# Runs on every apply"))
                self.assertIn('SCRIPT="$HOME/.local/user_scripts/instances_reconcile.sh"\nif [ ! -x "$SCRIPT" ]; then\n', text)


if __name__ == "__main__":
    unittest.main()
