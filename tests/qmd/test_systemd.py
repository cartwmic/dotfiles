"""The Linux qmd-refresh timer (docs/qmd.md "Linux timer"): units, loader 93 and the ignore rules, rendered from the real source.

Static: the service, the timer, the load script and `.chezmoiignore` are rendered with a throwaway config and HOME. Behaviour: the
load script runs as a real process against a fake systemctl; the service's runner is run against a fake qmd-refresh that exits 75.
Nothing here calls the real systemctl, qmd or heavy-gate.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_schedule import Chezmoi, RUNNER, SYS, render
from test_qmd import REPO

SERVICE = REPO / "dot_config/systemd/user/qmd-refresh.service.tmpl"
TIMER = REPO / "dot_config/systemd/user/qmd-refresh.timer.tmpl"
LOADER = REPO / "run_onchange_after_93_qmd_refresh_systemd.sh.tmpl"
CHECK = REPO / "dot_local/user_scripts/executable_qmd_refresh_check.py"
IGNORE = REPO / ".chezmoiignore"
LINUX = sys.platform.startswith("linux")
UNIT_PATHS = (".config/systemd/user/qmd-refresh.service", ".config/systemd/user/qmd-refresh.timer")
LOADER_NAME = "93_qmd_refresh_systemd.sh"
CHECK_PATH = ".local/user_scripts/qmd_refresh_check.py"
ALL = (*UNIT_PATHS, LOADER_NAME, CHECK_PATH)
OFF = "qmd:\n  refresh:\n    enabled: false"


def ignored(profile, os_name="linux", data="", timer_installed=False):
    """The paths of the rendered .chezmoiignore that name the Linux qmd timer, for the OS and profile given."""
    c = Chezmoi(profile, data)
    try:
        if timer_installed:
            d = c.home / ".config/systemd/user"
            d.mkdir(parents=True)
            (d / "qmd-refresh.timer").write_text("")
        text = IGNORE.read_text().replace(".chezmoi.os", '"%s"' % os_name)
        r = c.run("execute-template", stdin=text)
        return {l.strip() for l in r.stdout.splitlines()
                if l.strip() in ALL}
    finally:
        c.close()


class UnitTest(unittest.TestCase):
    def service(self, data=""):
        return render(SERVICE, data=data)[0].stdout

    def timer(self, data=""):
        return render(TIMER, data=data)[0].stdout

    def test_wait_is_the_interval_in_seconds(self):
        for minutes in (60, 45):
            with self.subTest(minutes=minutes):
                data = "qmd:\n  refresh:\n    intervalMinutes: %d" % minutes
                self.assertIn("ExecStart=%%h/.local/bin/qmd-refresh-scheduled --wait %d\n" % (minutes * 60), self.service(data))
                t = self.timer(data)
                self.assertIn("OnActiveSec=%dmin\n" % minutes, t)
                self.assertIn("OnUnitInactiveSec=%dmin\n" % minutes, t)

    def test_start_timeout_is_the_wait_plus_a_four_hour_run_budget(self):
        for minutes in (60, 45):
            with self.subTest(minutes=minutes):
                data = "qmd:\n  refresh:\n    intervalMinutes: %d" % minutes
                lines = self.service(data).splitlines()
                self.assertIn("TimeoutStartSec=%d" % (minutes * 60 + 4 * 3600), lines)
                self.assertNotIn("TimeoutStartSec=infinity", lines)

    def test_service_shape(self):
        lines = [l for l in self.service().splitlines() if l and not l.startswith("#")]
        self.assertIn("Type=oneshot", lines)
        # heavy-gate may wait up to the interval (3600 s) and the job gets 4 h more; infinity let a stuck embed run for 50 h.
        self.assertIn("TimeoutStartSec=%d" % (3600 + 4 * 3600), lines)
        self.assertIn("SuccessExitStatus=75", lines)          # a skip is not a failure
        self.assertFalse([l for l in lines if l.startswith("Nice=")], "qmd-refresh already niceness-adjusts its job")
        starts = [l for l in lines if l.startswith("ExecStart=")]
        self.assertEqual(len(starts), 2)
        self.assertTrue(starts[0].startswith("ExecStart=%h/.local/bin/qmd-refresh-scheduled --wait "))
        self.assertTrue(starts[1].endswith("qmd_refresh_check.py collections"))
        conds = [l for l in lines if l.startswith("ExecCondition=")]
        self.assertEqual(len(conds), 1)
        self.assertTrue(conds[0].endswith("qmd_refresh_check.py enabled"))
        self.assertLess(lines.index(conds[0]), lines.index(starts[0]))
        self.assertTrue(any(l.startswith("Environment=PATH=") and "mise/shims" in l for l in lines))
        # The embed must not starve etcd on a homelab node: at most 2 cores, idle-only scheduling.
        self.assertIn("CPUQuota=200%", lines)
        self.assertIn("CPUSchedulingPolicy=idle", lines)

    def test_timer_shape(self):
        lines = [l for l in self.timer().splitlines() if l and not l.startswith("#")]
        self.assertIn("RandomizedDelaySec=120", lines)
        self.assertIn("WantedBy=timers.target", lines)
        self.assertFalse([l for l in lines if l.startswith(("OnBootSec", "Persistent", "OnCalendar"))], "loading must not start a heavy job")

    def test_off_renders_empty_units_without_error(self):
        self.assertEqual(self.service(OFF).strip(), "")
        self.assertEqual(self.timer(OFF).strip(), "")

    def test_a_bad_interval_fails_the_render(self):
        r, _ = render(SERVICE, data="qmd:\n  refresh:\n    intervalMinutes: 5", check=False)
        self.assertNotEqual(r.returncode, 0)

    @unittest.skipUnless(LINUX and shutil.which("systemd-analyze"), "systemd-analyze on Linux needed")
    def test_systemd_accepts_the_rendered_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "qmd-refresh.service").write_text(self.service())
            (d / "qmd-refresh.timer").write_text(self.timer())
            r = subprocess.run(["systemd-analyze", "--user", "verify", str(d / "qmd-refresh.timer"), str(d / "qmd-refresh.service")],
                               capture_output=True, text=True, timeout=60)
            # The scripts the service names are not installed in a scratch HOME; any other complaint is a real one.
            bad = [l for l in r.stderr.splitlines() if l.strip() and "Command" not in l and "not executable" not in l and "No such file" not in l]
            self.assertEqual(bad, [], r.stderr)


class IgnoreTest(unittest.TestCase):
    def test_personal_linux_gets_all_four(self):
        self.assertEqual(ignored("personal"), set())

    def test_personal_linux_off_ignores_the_units_and_keeps_the_loader_until_the_timer_is_gone(self):
        self.assertEqual(ignored("personal", data=OFF, timer_installed=True), set(UNIT_PATHS))
        self.assertEqual(ignored("personal", data=OFF, timer_installed=False), {*UNIT_PATHS, LOADER_NAME})

    def test_work_termux_and_macos_get_nothing(self):
        for profile, os_name in (("axon-work-computer", "linux"), ("termux", "linux"), ("personal", "darwin"), ("axon-work-computer", "darwin")):
            with self.subTest(profile=profile, os=os_name):
                self.assertEqual(ignored(profile, os_name), set(ALL))

    @unittest.skipUnless(LINUX, "container mode is Linux only, and the container template checks the real OS")
    def test_container_mode_gets_nothing(self):
        # The agent host pod has no systemd user manager: all four paths are ignored, and nothing is left for the loader to clean up.
        self.assertEqual(ignored("personal", data="container:\n  enabled: true"), set(ALL))
        self.assertEqual(ignored("personal", data="container:\n  enabled: true\nqmd:\n  refresh:\n    enabled: false"), set(ALL))

    @unittest.skipUnless(LINUX, "chezmoi managed on the real OS")
    def test_managed_set_on_each_profile(self):
        want = {*UNIT_PATHS, CHECK_PATH}
        for profile, on in (("personal", True), ("axon-work-computer", False), ("termux", False)):
            c = Chezmoi(profile)
            try:
                got = set(c.run("managed").stdout.split())
            finally:
                c.close()
            with self.subTest(profile=profile):
                self.assertEqual(want & got, want if on else set())


FAKE_SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$FAKE/calls"
case "$*" in
  "--user show-environment") [ -z "${NO_MANAGER:-}" ] ;;
  "--user is-active --quiet qmd-refresh.timer") [ -f "$FAKE/active" ] ;;
  "--user restart qmd-refresh.timer") touch "$FAKE/active" ;;
  "--user disable --now qmd-refresh.timer") [ -n "${STUCK:-}" ] || rm -f "$FAKE/active" ;;
  *) : ;;
esac
"""


class LoaderTest(unittest.TestCase):
    def run_loader(self, data="", installed=True, row="true", check=True, **env):
        """row is the `enabled:` value of the approval row (None: the file has no qmd-refresh row); check False leaves qmd_refresh_check.py uninstalled."""
        script = render(LOADER, data=data)[0].stdout
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home, fake, bin_ = root / "home", root / "fake", root / "bin"
        units = home / ".config/systemd/user"
        for d in (units, fake, bin_):
            d.mkdir(parents=True)
        (bin_ / "systemctl").write_text(FAKE_SYSTEMCTL)
        (bin_ / "uname").write_text("#!/bin/sh\necho Linux\n")
        for f in bin_.iterdir():
            f.chmod(0o755)
        if installed:
            (units / "qmd-refresh.service").write_text("")
            (units / "qmd-refresh.timer").write_text("")
        (fake / "active").write_text("")   # the timer is running when the loader starts (a paused one must be stopped; a loaded one is restarted)
        if check:
            (home / ".local/user_scripts").mkdir(parents=True)
            (home / ".local/user_scripts/qmd_refresh_check.py").write_text(CHECK.read_text())
        approvals = root / "approvals.yaml"
        approvals.write_text("schedules:\n" + ("" if row is None else
                             "  qmd-refresh:\n    kind: systemd-user-timer\n    enabled: %s\n    hosts: [testhost]\n    approved_by: michael\n    approved_at: \"2026-12-03\"\n" % row))
        p = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=30,
                           env=dict(env, HOME=str(home), FAKE=str(fake), PATH="%s:%s" % (bin_, SYS), SCHEDULE_APPROVALS_FILE=str(approvals),
                                    STEWARD_HOSTNAME="testhost", QMD_REFRESH_LOG_DIR=str(root / "logs")))
        calls = (fake / "calls").read_text().splitlines() if (fake / "calls").exists() else []
        return p, [c.replace("--user ", "") for c in calls], units

    def test_enabled_enables_restarts_and_checks_active(self):
        p, calls, _ = self.run_loader()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([c for c in calls if c != "show-environment"],
                         ["daemon-reload", "enable qmd-refresh.timer", "restart qmd-refresh.timer", "is-active --quiet qmd-refresh.timer"])

    def test_a_paused_row_leaves_the_timer_stopped_and_never_restarts_it(self):
        # 2026-12-07: an apply re-ran this loader, it restarted a timer that had been stopped on purpose, and an embed ran for 2.5 h.
        for row in ("false", None):
            with self.subTest(row=row):
                p, calls, units = self.run_loader(row=row)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual([c for c in calls if c != "show-environment"],
                                 ["daemon-reload", "disable --now qmd-refresh.timer", "is-active --quiet qmd-refresh.timer"])
                self.assertIn("left stopped", p.stdout)
                self.assertEqual(len(list(units.iterdir())), 2)   # the units stay installed; only the timer is off

    def test_a_paused_row_with_a_timer_that_will_not_stop_fails_the_apply(self):
        p, calls, _ = self.run_loader(row="false", STUCK="1")
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("restart qmd-refresh.timer", calls)

    def test_a_missing_check_script_fails_the_apply_without_starting_the_timer(self):
        p, calls, _ = self.run_loader(check=False)
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("restart qmd-refresh.timer", calls)
        self.assertNotIn("enable qmd-refresh.timer", calls)

    def test_enabled_without_the_units_fails_the_apply(self):
        p, calls, _ = self.run_loader(installed=False)
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("restart qmd-refresh.timer", calls)

    def test_disabled_stops_the_timer_removes_both_units_and_reloads(self):
        p, calls, units = self.run_loader(data=OFF)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([c for c in calls if c != "show-environment"],
                         ["disable --now qmd-refresh.timer", "is-active --quiet qmd-refresh.timer", "daemon-reload"])
        self.assertEqual(list(units.iterdir()), [])

    def test_disabled_but_the_timer_will_not_stop_fails_and_keeps_the_units(self):
        p, _, units = self.run_loader(data=OFF, STUCK="1")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(len(list(units.iterdir())), 2)

    def test_no_systemd_user_manager_is_a_notice_and_a_clean_exit(self):
        p, calls, _ = self.run_loader(NO_MANAGER="1")
        self.assertEqual(p.returncode, 0)
        self.assertIn("no systemd user manager", p.stdout)
        self.assertEqual(calls, ["show-environment"])

    def test_the_rendered_script_changes_with_the_setting_and_names_the_check_script(self):
        a = render(LOADER)[0].stdout
        self.assertNotEqual(a, render(LOADER, data="qmd:\n  refresh:\n    intervalMinutes: 45")[0].stdout)
        self.assertNotEqual(a, render(LOADER, data=OFF)[0].stdout)
        self.assertRegex(a, r"# check: [0-9a-f]{64}")


class RunnerOn75Test(unittest.TestCase):
    """The service's first ExecStart is the runner; a refresh that skips (75) stays 75, which SuccessExitStatus=75 accepts."""

    def test_a_skipped_refresh_exits_75(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "qmd-refresh"
            fake.write_text("#!/bin/sh\necho 'qmd-refresh: another refresh is running' >&2\nexit 75\n")
            fake.chmod(0o755)
            p = subprocess.run(["/bin/sh", str(RUNNER), "--wait", "3600"], capture_output=True, text=True, timeout=60,
                               env=dict(HOME=str(root), PATH=SYS, QMD_REFRESH_BIN=str(fake), QMD_REFRESH_LOG_DIR=str(root / "logs")))
            self.assertEqual(p.returncode, 75, p.stderr)


if __name__ == "__main__":
    unittest.main()
