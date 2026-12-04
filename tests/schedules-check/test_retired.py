"""The retired schedules-check timer: its units and loader are gone from the source, a one-shot script removes them where they are still installed,
and .chezmoiignore runs that script only on a Linux host that still has the timer. The retire script runs against a fake systemctl; nothing touches
the real systemd. .chezmoiignore is rendered from the real source with the profile and OS overridden.
Run: python3 -m unittest discover -s tests/schedules-check
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
IGNORE = REPO / ".chezmoiignore"
RETIRE = REPO / "run_onchange_after_91_retire_schedules_check_timer.sh"
RETIRE_DEST = "91_retire_schedules_check_timer.sh"
UNITS = ("schedules-check.service", "schedules-check.timer")


def ignored(profile="personal", os_name="linux", installed=False):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("{}\n")
        dest = Path(tmp) / "dest"
        (dest / ".config/systemd/user").mkdir(parents=True)
        if installed:
            (dest / ".config/systemd/user/schedules-check.timer").write_text("")
        override = {"profile": profile, "chezmoi": {"os": os_name, "destDir": str(dest)}}
        r = subprocess.run(["chezmoi", "--source", str(REPO), "--config", str(cfg), "execute-template", "--override-data", json.dumps(override)],
                           input=IGNORE.read_text(), capture_output=True, text=True, timeout=120, env={**os.environ, "HOME": tmp})
    assert r.returncode == 0, r.stderr
    return {line.strip() for line in r.stdout.splitlines() if line.strip() and not line.startswith("#")}


class SourceTest(unittest.TestCase):
    def test_the_units_the_loader_and_its_setting_are_gone_from_the_source(self):
        for name in UNITS:
            for suffix in ("", ".tmpl"):
                self.assertFalse((REPO / "dot_config/systemd/user" / (name + suffix)).exists(), name + suffix)
        self.assertFalse((REPO / "run_onchange_after_91_schedules_check_systemd.sh.tmpl").exists())
        self.assertFalse((REPO / ".chezmoitemplates/schedules_check_config").exists())

    def test_nothing_in_the_source_can_turn_the_timer_back_on(self):
        # A source file that enables the old timer or reads the old setting would let an apply bring it back.
        # Only the retire script, this test and the docs and ignore lines that explain the retirement may name them.
        allowed = {RETIRE.name, "test_retired.py", "profiles.md", "container-mode.md", ".chezmoiignore", "test_t3_pin_check.py"}
        hits = []
        for p in REPO.rglob("*"):
            if not p.is_file() or ".git" in p.parts or "fixtures" in p.parts or "golden-effects" in p.parts or p.suffix in {".jsonl", ".txt"}:
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if ("enable schedules-check" in text or "enable --now schedules-check" in text or "schedulesCheck" in text) and p.name not in allowed:
                hits.append(str(p.relative_to(REPO)))
        self.assertEqual(hits, [])


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class GateTest(unittest.TestCase):
    def test_the_retire_script_runs_only_where_the_old_timer_is_still_installed(self):
        self.assertNotIn(RETIRE_DEST, ignored(installed=True))
        self.assertNotIn(RETIRE_DEST, ignored(profile="axon-work-computer", installed=True))
        self.assertIn(RETIRE_DEST, ignored(installed=False))
        self.assertIn(RETIRE_DEST, ignored(profile="axon-work-computer", installed=False))

    def test_other_systems_never_run_it(self):
        for profile, os_name in (("personal", "darwin"), ("axon-work-computer", "darwin"), ("termux", "android")):
            self.assertIn(RETIRE_DEST, ignored(profile=profile, os_name=os_name, installed=True), (profile, os_name))


class RetireTest(unittest.TestCase):
    def run_retire(self, installed=True, active=False, systemd=True):
        with tempfile.TemporaryDirectory() as tmp:
            home, bin_ = Path(tmp) / "home", Path(tmp) / "bin"
            (home / ".config/systemd/user").mkdir(parents=True)
            bin_.mkdir()
            if installed:
                for n in UNITS:
                    (home / ".config/systemd/user" / n).write_text("")
            log = Path(tmp) / "calls"
            (bin_ / "systemctl").write_text('#!/bin/sh\necho "$*" >> "%s"\n[ "$2" = show-environment ] && [ "%s" = no ] && exit 1\n[ "$2" = is-active ] && [ "%s" = no ] && exit 3\nexit 0\n'
                                            % (log, "yes" if systemd else "no", "yes" if active else "no"))
            (bin_ / "systemctl").chmod(0o755)
            p = subprocess.run(["sh", str(RETIRE)], capture_output=True, text=True, env={"HOME": str(home), "PATH": "%s:/usr/bin:/bin" % bin_})
            self.units = sorted(x.name for x in (home / ".config/systemd/user").iterdir())
            return p, log.read_text().splitlines() if log.exists() else []

    def test_it_stops_and_disables_the_timer_removes_both_units_and_reloads(self):
        p, calls = self.run_retire()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.units, [])
        self.assertEqual([c for c in calls if "show-environment" not in c],
                         ["--user disable --now schedules-check.timer", "--user is-active --quiet schedules-check.timer", "--user daemon-reload"])
        self.assertFalse(any(c.startswith(("--user enable", "--user start", "--user restart")) for c in calls), "the retire script must never enable or start the timer")

    def test_it_is_idempotent_when_the_units_are_already_gone(self):
        p, calls = self.run_retire(installed=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.units, [])

    def test_it_fails_and_keeps_the_units_when_the_timer_will_not_stop(self):
        p, calls = self.run_retire(active=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("could not stop schedules-check.timer", p.stdout)
        self.assertEqual(self.units, list(UNITS))
        self.assertNotIn("--user daemon-reload", calls)

    def test_a_host_with_no_systemd_user_manager_is_a_clean_notice(self):
        p, calls = self.run_retire(systemd=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.units, list(UNITS))
        self.assertNotIn("--user disable --now schedules-check.timer", calls)


if __name__ == "__main__":
    unittest.main()
