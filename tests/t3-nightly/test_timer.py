"""The timer of the nightly update job: its times come from the settings, and the approval row switches it. Real chezmoi, and a stand-in systemctl whose timer is a file."""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from nightly import ROOT, SETTINGS, Case  # noqa: E402

CONFIG = "dot_config/private_agent-harness/"
SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$HOME/systemctl.calls"
case $2 in
  is-enabled|is-active) [ -f "$HOME/timer.on" ] ;;
  show) echo no ;;
  restart) touch "$HOME/timer.on" ;;
  disable) rm -f "$HOME/timer.on" ;;
esac
"""


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class TheTimer(Case):
    def setUp(self):
        super().setUp()
        self.src = self.home / "src"
        (self.src / CONFIG).mkdir(parents=True)
        for name in ("schedule-approvals.yaml", "t3-nightly.json"):
            (self.src / CONFIG / name).write_text((ROOT / CONFIG / name).read_text())
        (self.home / "bin").mkdir()
        (self.home / "bin/systemctl").write_text(SYSTEMCTL)
        (self.home / "bin/systemctl").chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.home / "bin", os.environ["PATH"]), "LANG": "C.UTF-8"}

    def rendered(self, name, profile="personal"):
        config = self.home / "chezmoi.json"
        config.write_text(json.dumps({"data": {"profile": profile}}))
        done = subprocess.run(["chezmoi", "--source", str(self.src), "--config", str(config), "execute-template"], input=(ROOT / name).read_text(), env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_it_starts_at_every_time_of_the_settings_once(self):
        text = self.rendered("dot_config/systemd/user/t3-nightly.timer.tmpl")
        self.assertEqual(re.findall(r"^OnCalendar=\*-\*-\* (\d\d:\d\d):00 UTC$", text, re.M), sorted({at for row in SETTINGS["machines"] for at in row["at"]}))
        self.assertIn("\nAccuracySec=30s\n\n[Install]\nWantedBy=timers.target\n", text)

    def load(self):
        done = subprocess.run(["sh"], input=self.rendered("run_after_98_t3_nightly_systemd.sh.tmpl"), env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return (self.home / "timer.on").exists()

    @unittest.skipUnless(sys.platform == "linux", "the script is empty off Linux")
    def test_the_row_switches_the_timer_on_and_off(self):
        self.assertFalse(self.load())   # as delivered
        rows, here = self.src / CONFIG / "schedule-approvals.yaml", os.uname().nodename.split(".")[0]
        head, mine = rows.read_text().split("  t3-nightly:\n")
        on = mine.replace("enabled: false", "enabled: true", 1).replace("[omarchy]", "[%s]" % here, 1)
        rows.write_text(head + "  t3-nightly:\n" + on)
        self.assertTrue(self.load())
        rows.write_text(head + "  t3-nightly:\n" + on.replace("[%s]" % here, "[another-host]", 1))
        self.assertFalse(self.load())

    def test_the_loader_is_empty_on_the_other_profiles(self):
        for profile in ("axon-work-computer", "termux"):
            self.assertEqual(self.rendered("run_after_98_t3_nightly_systemd.sh.tmpl", profile).strip(), "")


if __name__ == "__main__":
    unittest.main()
