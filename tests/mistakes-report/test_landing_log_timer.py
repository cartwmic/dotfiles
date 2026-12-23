"""landing-log-copy.timer: the desktop sends the landing log to the agent host once a day, and a copy that fails is a failed unit.

The real chezmoi renders the loader and the ignore file; the loader runs against a fake systemctl, and the unit's own command runs the real script on a throwaway
home. Nothing touches the real systemd and nothing reaches the agent host.
"""
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from landing_log_row import with_row  # noqa: E402

UNITS = REPO / "dot_config/systemd/user"
LOADER = REPO / "run_onchange_after_87_landing_log_copy_systemd.sh.tmpl"
NAMES = ("landing-log-copy.service", "landing-log-copy.timer")
MANAGED = {*(".config/systemd/user/" + n for n in NAMES), "87_landing_log_copy_systemd.sh"}


def render(path, data=None, hostname="omarchy", os_name="linux", profile="personal", row=None):
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("{}\n")
        run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(config), "--destination", tmp, "execute-template", "--override-data",
                              json.dumps({**(data or {}), "profile": profile, "chezmoi": {"os": os_name, "hostname": hostname}})],
                             input=path.read_text() if row is None else with_row(path.read_text(), **row), capture_output=True, text=True, env=source_tree.chezmoi_env(tmp), timeout=120)
    assert run.returncode == 0, run.stderr
    return run.stdout


class UnitTest(unittest.TestCase):
    def test_it_runs_the_copy_once_a_day_at_the_hour_the_old_timer_did(self):
        lines = (UNITS / "landing-log-copy.timer").read_text().splitlines()
        self.assertEqual([line for line in lines if line.startswith(("OnCalendar", "Persistent", "WantedBy"))], ["OnCalendar=*-*-* 08:00:00 UTC", "Persistent=true", "WantedBy=timers.target"])

    def test_a_failed_copy_is_a_failed_unit(self):
        # No leading "-": systemd must not swallow the exit code. The command itself, on a home with no landing log, ends with one and says why.
        start = [line for line in (UNITS / "landing-log-copy.service").read_text().splitlines() if line.startswith("ExecStart")]
        self.assertEqual(start, ["ExecStart=/usr/bin/python3 %h/.local/share/mistakes-report/copy_landing_log.py"])
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / ".local/share/mistakes-report"
            folder.mkdir(parents=True)
            shutil.copy(REPO / "dot_local/share/mistakes-report/copy_landing_log.py", folder)
            done = subprocess.run(shlex.split(start[0].partition("=")[2].replace("%h", home)), capture_output=True, text=True, env={"HOME": home, "PATH": "/usr/bin:/bin"})
        self.assertEqual(done.returncode, 1)
        self.assertIn("copy_landing_log: failed", done.stderr)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class GateTest(unittest.TestCase):
    def left_out(self, **kw):
        return MANAGED & {line.strip() for line in render(REPO / ".chezmoiignore", **kw).splitlines()}

    def test_only_the_desktop_has_it(self):
        self.assertEqual(self.left_out(), set())
        for kw in ({"os_name": "darwin"}, {"profile": "axon-work-computer", "os_name": "darwin"}, {"data": {"agentHost": {"disableTimers": True}}}):
            with self.subTest(**kw):
                self.assertEqual(self.left_out(**kw), MANAGED)


@unittest.skipUnless(shutil.which("chezmoi") and sys.platform.startswith("linux"), "the loader is for Linux and needs chezmoi")
class LoaderTest(unittest.TestCase):
    def load(self, installed=True, active=True, row={}, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            home, bin_, log = Path(tmp) / "home", Path(tmp) / "bin", Path(tmp) / "calls"
            units = home / ".config/systemd/user"
            units.mkdir(parents=True)
            bin_.mkdir()
            for name in NAMES if installed else ():
                (units / name).write_text("")
            (bin_ / "systemctl").write_text('#!/bin/sh\necho "$*" >> "%s"\n[ "$2" = is-active ] && [ %s = no ] && exit 3\nexit 0\n' % (log, "yes" if active else "no"))
            (bin_ / "systemctl").chmod(0o755)
            done = subprocess.run(["sh"], input=render(LOADER, row=row, **kw), capture_output=True, text=True, env={"HOME": str(home), "PATH": "%s:/usr/bin:/bin" % bin_})
            return done, [c.removeprefix("--user ") for c in log.read_text().splitlines() if "show-environment" not in c], sorted(p.name for p in units.iterdir())

    def test_the_desktop_starts_the_timer_and_does_not_run_the_copy(self):
        done, calls, _ = self.load()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(calls, ["daemon-reload", "enable landing-log-copy.timer", "restart landing-log-copy.timer", "is-active --quiet landing-log-copy.timer"])

    def test_a_timer_that_does_not_start_or_units_that_are_missing_fail_the_apply(self):
        self.assertEqual(self.load(active=False)[0].returncode, 1)
        self.assertEqual(self.load(installed=False)[0].returncode, 1)

    def test_a_host_its_approval_row_does_not_name_keeps_the_timer_stopped(self):
        done, calls, left = self.load(hostname="another-host", active=False)
        self.assertEqual((done.returncode, calls, left), (0, ["disable --now landing-log-copy.timer", "is-active --quiet landing-log-copy.timer"], list(NAMES)), done.stdout)

    def test_the_timer_stays_off_without_a_row_that_is_on_and_says_who_approved_it_and_when(self):
        for row in ({"enabled": False}, {"approved_by": ""}, {"approved_at": ""}):
            with self.subTest(**row):
                self.assertEqual(self.load(row=row, active=False)[1], ["disable --now landing-log-copy.timer", "is-active --quiet landing-log-copy.timer"])

    def test_the_real_row_starts_the_timer_only_when_it_names_an_approval(self):
        rows = (REPO / "dot_config/private_agent-harness/schedule-approvals.yaml").read_text()
        block = rows.partition("\n  landing-log-copy:\n")[2].partition("notes:")[0]
        approved = "enabled: true" in block and 'approved_by: ""' not in block and 'approved_at: ""' not in block
        self.assertEqual("restart landing-log-copy.timer" in self.load(row=None, active=approved)[1], approved)

    def test_the_agent_host_switch_stops_the_timer_and_then_removes_its_units(self):
        done, calls, left = self.load(active=False, data={"agentHost": {"disableTimers": True}})
        self.assertEqual((done.returncode, calls[0], calls[-1], left), (0, "disable --now landing-log-copy.timer", "daemon-reload", []), done.stdout)


if __name__ == "__main__":
    unittest.main()
