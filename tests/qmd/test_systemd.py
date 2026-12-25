"""The Linux qmd-refresh timer (docs/qmd.md "Linux timer"): units, loader 93 and the ignore rules, rendered from the real source.

Static: the service, the timer, the load script and `.chezmoiignore` are rendered with a throwaway config and HOME. Behaviour: the
load script runs as a real process against a fake systemctl; the service's runner is run against a fake qmd-refresh that exits 75.
Nothing here calls the real systemctl, qmd or heavy-gate.
"""
import json
import os
import re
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
        self.assertIn("Environment=QMD_COLLECTIONS_ALLOW_EMPTY=cursor-sessions,antigravity-sessions", lines)
        # The embed must not starve etcd on a homelab node: at most 2 cores, idle-only scheduling.
        self.assertIn("CPUQuota=200%", lines)
        self.assertIn("CPUSchedulingPolicy=idle", lines)

    def test_service_allows_empty_cursor_and_antigravity_without_failing_hourly_check(self):
        # Personal Linux hosts that have never used Cursor or Antigravity still declare those collections in index.yml;
        # the unit's QMD_COLLECTIONS_ALLOW_EMPTY keeps them from failing the hourly check while core collections still fail.
        m = re.search(r"^Environment=QMD_COLLECTIONS_ALLOW_EMPTY=(.+)$", self.service(), re.M)
        self.assertIsNotNone(m)
        allow = m.group(1)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            def run_list(body):
                fake = d / "qmd"
                fake.write_text("#!/bin/sh\ncat <<'EOF'\n%s\nEOF\n" % body)
                fake.chmod(0o755)
                env = dict(os.environ, QMD_BIN=str(fake), QMD_COLLECTIONS_ALLOW_EMPTY=allow,
                           QMD_REFRESH_LOG_DIR=str(d / "logs"))
                return subprocess.run([sys.executable, "-I", str(CHECK), "collections"],
                                      capture_output=True, text=True, env=env, timeout=30)
            ok_out = (
                "Collections (4):\n\n"
                "notes (qmd://notes/)\n  Pattern:  */*.md\n  Files:    40\n  Updated:  1h ago\n\n"
                "sessions (qmd://sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    900\n  Updated:  1h ago\n\n"
                "cursor-sessions (qmd://cursor-sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    0\n  Updated:  0s ago\n\n"
                "antigravity-sessions (qmd://antigravity-sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    0\n  Updated:  0s ago\n"
            )
            r_ok = run_list(ok_out)
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            r_bad = run_list(ok_out.replace("Files:    900", "Files:    0"))
            self.assertEqual(r_bad.returncode, 1)
            self.assertIn("sessions", r_bad.stderr)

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
            runtime = d / "runtime"
            runtime.mkdir(mode=0o700)
            r = subprocess.run(["systemd-analyze", "--user", "verify", str(d / "qmd-refresh.timer"), str(d / "qmd-refresh.service")],
                               capture_output=True, text=True, timeout=60, env=dict(os.environ, XDG_RUNTIME_DIR=str(runtime)))
            # The runner may not be installed on this machine; any other complaint is a real one.
            missing = r"qmd-refresh\.service: Command .+/\.local/bin/qmd-refresh-scheduled is not executable: "
            bad = [l for l in r.stderr.splitlines() if l.strip() and not re.match(missing, l)]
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


def without_probe(calls):
    """The systemctl calls after the loader's own `show-environment` probe."""
    return [c for c in calls if c != "show-environment"]


FAKE_SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$FAKE/calls"
[ -n "${FAIL_ON:-}" ] && [ "${FAIL_ON:-}" = "${2:-}" ] && exit 1
case "$*" in
  "--user show-environment") [ -z "${NO_MANAGER:-}" ] ;;
  "--user is-active --quiet qmd-refresh.timer") [ -f "$FAKE/active" ] ;;
  "--user restart qmd-refresh.timer") [ -n "${RESTART_LEAVES_INACTIVE:-}" ] || touch "$FAKE/active" ;;
  "--user disable --now qmd-refresh.timer") if [ -n "${STUCK:-}" ]; then exit 1; else rm -f "$FAKE/active"; fi ;;
  *) : ;;
esac
"""


class LoaderTest(unittest.TestCase):
    def run_loader(self, data="", installed=True, row="true", hosts="[testhost]", approved_by="michael", approvals=True, check=True, active=None,
                   root=None, **env):
        """Runs the rendered loader as a real process against the fake systemctl and (unless `check` says otherwise) the real qmd_refresh_check.py.

        row: the `enabled:` value of the qmd-refresh approval row (None: the file has no such row); approvals False: no approvals file at all.
        check: True installs the real check script, False leaves it uninstalled, an int N installs a Python stub that exits N.
        active: whether the timer is running when the loader starts (default: running when the setting is off, stopped otherwise).
        Returns (process, systemctl calls, units dir, scratch root); the loader's own log is read with self.lines(root).
        The calls include the loader's `show-environment` probe; tests that list the rest of the calls use without_probe()."""
        script = render(LOADER, data=data)[0].stdout
        if root is None:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            root = Path(tmp.name)
        home, fake, bin_ = root / "home", root / "fake", root / "bin"
        units = home / ".config/systemd/user"
        for d in (units, fake, bin_):
            d.mkdir(parents=True, exist_ok=True)
        (bin_ / "systemctl").write_text(FAKE_SYSTEMCTL)
        (bin_ / "uname").write_text("#!/bin/sh\necho Linux\n")
        for f in bin_.iterdir():
            f.chmod(0o755)
        if installed:
            (units / "qmd-refresh.service").write_text("")
            (units / "qmd-refresh.timer").write_text("")
        (fake / "calls").unlink(missing_ok=True)
        (fake / "active").unlink(missing_ok=True)
        if bool(data) if active is None else active:
            (fake / "active").write_text("")
        if check is not False:
            (home / ".local/user_scripts").mkdir(parents=True, exist_ok=True)
            stub = home / ".local/user_scripts/qmd_refresh_check.py"
            stub.write_text(CHECK.read_text() if check is True else "import sys\nsys.exit(%d)\n" % check)
        approvals_file = root / "approvals.yaml"
        if approvals:
            approvals_file.write_text("schedules:\n" + ("" if row is None else
                "  qmd-refresh:\n    kind: systemd-user-timer\n    enabled: %s\n    hosts: %s\n    approved_by: %s\n    approved_at: \"2026-12-03\"\n"
                % (row, hosts, approved_by)))
        p = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=30,
                           env=dict(env, HOME=str(home), FAKE=str(fake), PATH="%s:%s" % (bin_, SYS), SCHEDULE_APPROVALS_FILE=str(approvals_file),
                                    STEWARD_HOSTNAME="testhost", QMD_REFRESH_LOG_DIR=env.get("QMD_REFRESH_LOG_DIR", str(root / "logs"))))
        calls = (fake / "calls").read_text().splitlines() if (fake / "calls").exists() else []
        return p, [c.replace("--user ", "") for c in calls], units, root

    def lines(self, root, name="qmd-refresh-loader.jsonl"):
        f = root / "logs" / name
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def assertLogged(self, root, outcome, reason):
        """Exactly one line in the loader's own log, with the fields the docs name, and this outcome and reason."""
        got = self.lines(root)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(sorted(got[0]), ["action", "duration_s", "outcome", "reason", "ts"])
        self.assertEqual(got[0]["action"], "loader")
        self.assertEqual((got[0]["outcome"], got[0]["reason"]), (outcome, reason))

    def test_enabled_enables_restarts_and_checks_active(self):
        # A real `enabled: true` row, read by the real check script; the timer starts stopped, so restart is what makes it active.
        p, calls, _, root = self.run_loader(active=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([c for c in calls if c != "show-environment"],
                         ["daemon-reload", "enable qmd-refresh.timer", "restart qmd-refresh.timer", "is-active --quiet qmd-refresh.timer"])
        self.assertLogged(root, "loaded", "loaded")
        self.assertEqual([l["outcome"] for l in self.lines(root, "qmd-refresh-check.jsonl")], ["enabled"])

    def test_a_paused_row_leaves_the_timer_stopped_and_never_restarts_it(self):
        # 2026-12-07: an apply re-ran this loader, it restarted a timer that had been stopped on purpose, and an embed ran for 2.5 h.
        cases = (("enabled: false", dict(row="false"), "disabled"),
                 ("no row", dict(row=None), "row-missing"),
                 ("host not listed", dict(hosts="[other]"), "host-not-listed"),
                 ("approval incomplete", dict(approved_by='""'), "approval-incomplete"),
                 ("unreadable", dict(approvals=False), "unreadable"))
        for name, kw, why in cases:
            with self.subTest(name):
                p, calls, units, root = self.run_loader(active=True, **kw)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(without_probe(calls), ["daemon-reload", "disable --now qmd-refresh.timer", "is-active --quiet qmd-refresh.timer"])
                self.assertIn("left stopped", p.stdout)
                self.assertEqual(len(list(units.iterdir())), 2)   # the units stay installed; only the timer is off
                self.assertFalse((root / "fake/active").exists())
                self.assertLogged(root, "paused", "row-does-not-allow")
                self.assertEqual([l["outcome"] for l in self.lines(root, "qmd-refresh-check.jsonl")], [why])

    def test_a_paused_row_with_a_timer_that_will_not_stop_fails_the_apply(self):
        p, calls, _, root = self.run_loader(row="false", active=True, STUCK="1")
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("restart qmd-refresh.timer", calls)
        self.assertIn("is-active --quiet qmd-refresh.timer", calls)   # set -e did not abort before the check
        self.assertLogged(root, "stuck", "will-not-stop")

    def test_a_missing_check_script_fails_the_apply_without_starting_the_timer(self):
        p, calls, _, root = self.run_loader(check=False)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(without_probe(calls), ["daemon-reload"])
        self.assertLogged(root, "check-missing", "check-script-not-installed")

    def test_a_check_that_crashes_fails_the_apply_and_touches_nothing(self):
        # A stub that exits 2 or 127 is not the check's refusal (1): the timer is neither started nor stopped.
        for n in (2, 127):
            with self.subTest(exit=n):
                p, calls, _, root = self.run_loader(check=n, active=True)
                self.assertEqual(p.returncode, 1)
                self.assertEqual(without_probe(calls), ["daemon-reload"])
                self.assertTrue((root / "fake/active").exists())
                self.assertLogged(root, "check-error", "check-exit-%d" % n)

    def test_enabled_without_the_units_fails_the_apply(self):
        p, calls, _, root = self.run_loader(installed=False)
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("restart qmd-refresh.timer", calls)
        self.assertLogged(root, "failed", "units-missing")

    def test_every_enabled_failure_path_is_logged(self):
        # Seeded faults: each way the enabled branch can fail leaves exactly one record naming it, and stops where it should.
        cases = (("daemon-reload", dict(FAIL_ON="daemon-reload"), "daemon-reload-failed", ["daemon-reload"]),
                 ("enable", dict(FAIL_ON="enable"), "enable-failed", ["daemon-reload", "enable qmd-refresh.timer"]),
                 ("restart", dict(FAIL_ON="restart"), "restart-failed", ["daemon-reload", "enable qmd-refresh.timer", "restart qmd-refresh.timer"]),
                 ("not active", dict(RESTART_LEAVES_INACTIVE="1"), "not-active",
                  ["daemon-reload", "enable qmd-refresh.timer", "restart qmd-refresh.timer", "is-active --quiet qmd-refresh.timer"]))
        for name, env, reason, want in cases:
            with self.subTest(name):
                p, calls, _, root = self.run_loader(active=False, **env)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(without_probe(calls), want)
                self.assertLogged(root, "failed", reason)

    def test_an_unnamed_abort_is_still_logged_with_its_status(self):
        # The off branch removes the units and reloads; a reload that fails aborts under set -e with no explicit path, and the trap still records it.
        p, _, _, root = self.run_loader(data=OFF, FAIL_ON="daemon-reload")
        self.assertEqual(p.returncode, 1)
        self.assertLogged(root, "failed", "failed with status 1")

    def test_disabled_stops_the_timer_removes_both_units_and_reloads(self):
        p, calls, units, root = self.run_loader(data=OFF)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([c for c in calls if c != "show-environment"],
                         ["disable --now qmd-refresh.timer", "is-active --quiet qmd-refresh.timer", "daemon-reload"])
        self.assertEqual(list(units.iterdir()), [])
        self.assertLogged(root, "unloaded", "qmd.refresh.enabled-false")

    def test_disabled_but_the_timer_will_not_stop_fails_and_keeps_the_units(self):
        p, _, units, root = self.run_loader(data=OFF, STUCK="1")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(len(list(units.iterdir())), 2)
        self.assertLogged(root, "stuck", "will-not-stop")

    def test_no_systemd_user_manager_is_a_notice_and_a_clean_exit(self):
        p, calls, _, root = self.run_loader(NO_MANAGER="1")
        self.assertEqual(p.returncode, 0)
        self.assertIn("no systemd user manager", p.stdout)
        self.assertEqual(calls, ["show-environment"])
        self.assertLogged(root, "skipped", "no-systemd-manager")

    def test_the_log_counts_runs_across_applies(self):
        # "How many runs, how many failed" is answered from the log alone: paused, then enabled, in the same log dir.
        _, _, _, root = self.run_loader(row="false", active=True)
        p, _, _, _ = self.run_loader(root=root, active=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([(l["outcome"], l["reason"]) for l in self.lines(root)], [("paused", "row-does-not-allow"), ("loaded", "loaded")])

    def test_a_log_that_cannot_be_written_does_not_change_the_exit_code(self):
        p, _, _, _ = self.run_loader(row="false", active=True, QMD_REFRESH_LOG_DIR="/proc/nope/logs")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_the_rendered_script_changes_with_the_setting_and_names_the_check_script(self):
        a = render(LOADER)[0].stdout
        self.assertNotEqual(a, render(LOADER, data="qmd:\n  refresh:\n    intervalMinutes: 45")[0].stdout)
        self.assertNotEqual(a, render(LOADER, data=OFF)[0].stdout)
        self.assertRegex(a, r"# check: [0-9a-f]{64}")
        self.assertRegex(a, r"# approval: [0-9a-f]{64}")

    def test_the_header_changes_with_the_row_and_only_the_gate_fields(self):
        # chezmoi re-runs a run_onchange script only when its rendered text changes: a row flip must change the text, a notes edit must not.
        text = LOADER.read_text()
        self.assertIn("schedule-approvals.yaml", text)
        line = next(l for l in text.splitlines() if l.startswith("# approval: "))[len("# approval: "):]
        inc = 'include "dot_config/private_agent-harness/schedule-approvals.yaml"'
        self.assertIn(inc, line)

        def row(enabled="true", hosts="[omarchy]", by="michael", at='"2026-12-03"', notes="a note"):
            return ("schedules:\n  other:\n    enabled: true\n  qmd-refresh:\n    enabled: %s\n    hosts: %s\n    approved_by: %s\n    approved_at: %s\n    notes: %s\n"
                    % (enabled, hosts, by, at, notes))

        def hash_of(yaml):
            c = Chezmoi()
            try:
                return c.run("execute-template", stdin=line.replace(inc, "`%s`" % yaml)).stdout.strip()
            finally:
                c.close()

        base = hash_of(row())
        self.assertRegex(base, r"^[0-9a-f]{64}$")
        self.assertEqual(hash_of(row(notes="another note")), base)
        self.assertEqual(hash_of(row().replace("enabled: true\n  qmd", "enabled: false\n  qmd", 1)), base)   # another row's enabled is not this row's
        seen = {base}
        for name, yaml in (("enabled", row(enabled="false")), ("hosts", row(hosts="[omarchy, other]")), ("approved_by", row(by="someone")),
                           ("approved_at", row(at='"2026-12-04"')), ("no row", "schedules:\n  other:\n    enabled: true\n"), ("no schedules", "version: 1\n")):
            with self.subTest(name):
                h = hash_of(yaml)
                self.assertRegex(h, r"^[0-9a-f]{64}$")
                if name not in ("no row", "no schedules"):
                    self.assertNotIn(h, seen)
                seen.add(h)
        self.assertEqual(hash_of("schedules:\n  other:\n    enabled: true\n"), hash_of("version: 1\n"))   # both are "no row": the same default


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
