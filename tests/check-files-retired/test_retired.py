"""The lock on the files of the safety checks and its ten-minute look (retired on 2026-12-24) leave every computer that had them, and the logs stay.

The timer is stopped by a one-shot script before its units go; the other files go through `.chezmoiremove`. The real chezmoi applies the real source to a throwaway
home, and the script runs against a fake systemctl: nothing touches the real systemd.

    python3 -m unittest discover -s tests/check-files-retired -v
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

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import data_for  # noqa: E402

RETIRE = REPO / "run_onchange_after_85_retire_check_files_timer.sh"
UNITS = ("check-files.service", "check-files.timer")
HOOKS = ".local/share/agent-harness/hooks/"
RETIRED = (HOOKS + "check_files.py", HOOKS + "check_files.json", HOOKS + "check_files_watch.py")
SAVED = ".local/state/agent-harness/check-files.json"
LOGS = (".local/state/agent-harness/browse-only.log", ".local/state/agent-ops/workflows.jsonl")


def chezmoi(tmp, home, data, *args, stdin=None, override=None):
    config = Path(tmp) / "chezmoi.yaml"
    config.write_text(json.dumps({"data": data}))
    extra = ["--override-data", json.dumps(override)] if override else []
    done = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(config), "--config-format", "yaml", "--destination", str(home), "--persistent-state",
                           str(Path(tmp) / "state.boltdb"), "--no-tty", "--force", *extra, *args], input=stdin, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)
    assert done.returncode == 0, done.stderr
    return done.stdout


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class AppliedHome(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "the desktop is Linux")
    def test_an_apply_takes_the_files_off_and_leaves_the_logs_and_the_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            for name in RETIRED + LOGS:
                (home / name).parent.mkdir(parents=True, exist_ok=True)
                (home / name).write_text("x")
            chezmoi(tmp, home, dict(data_for("personal"), profile="personal"), "apply", "--exclude=scripts,externals")
            self.assertEqual([n for n in RETIRED if (home / n).exists()], [])
            self.assertEqual([n for n in LOGS if (home / n).read_text() == "x"], list(LOGS))
            for name in ("browse_only_hook.py", "refuse_pattern_kill.py", "caller_limits.py"):
                self.assertTrue((home / HOOKS / name).is_file(), name)

    def test_every_profile_removes_them_the_work_computer_too(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                lines = chezmoi(tmp, Path(tmp) / "home", {}, "execute-template", stdin=(REPO / ".chezmoiremove").read_text(), override={"profile": profile}).splitlines()
                self.assertEqual(set(RETIRED) - set(lines), set())

    def test_the_script_runs_only_on_a_linux_host_that_still_has_the_timer(self):
        for os_name, installed, runs in (("linux", True, True), ("linux", False, False), ("darwin", True, False)):
            with self.subTest(os=os_name, installed=installed), tempfile.TemporaryDirectory() as tmp:
                units = Path(tmp) / "home/.config/systemd/user"
                units.mkdir(parents=True)
                if installed:
                    (units / "check-files.timer").write_text("")
                lines = chezmoi(tmp, Path(tmp) / "home", {}, "execute-template", stdin=(REPO / ".chezmoiignore").read_text(), override={"profile": "personal", "chezmoi": {"os": os_name}}).splitlines()
                self.assertEqual("85_retire_check_files_timer.sh" not in lines, runs)


class SourceTest(unittest.TestCase):
    def test_no_approval_row_and_no_list_of_agents_names_the_job(self):
        for name in ("dot_config/private_agent-harness/schedule-approvals.yaml", "dot_local/share/agent-harness/agents.json", ".chezmoidata.toml", "dot_local/bin/executable_dotfiles-apply"):
            self.assertIsNone(re.search(r"check[-_]files|checkFiles", (REPO / name).read_text()), name)


@unittest.skipUnless(sys.platform.startswith("linux"), "the script leaves every other system alone")
class RetireTest(unittest.TestCase):
    def run_retire(self, installed=True, active=False, systemd=True):
        with tempfile.TemporaryDirectory() as tmp:
            home, bin_, log = Path(tmp) / "home", Path(tmp) / "bin", Path(tmp) / "calls"
            units, cache = home / ".config/systemd/user", home / HOOKS / "__pycache__"
            for folder in (units, cache, bin_):
                folder.mkdir(parents=True)
            for name in UNITS if installed else ():
                (units / name).write_text("")
            for name in ("check_files.cpython-314.pyc", "check_files_watch.cpython-314.pyc", "other.cpython-314.pyc"):
                (cache / name).write_text("")
            (home / SAVED).parent.mkdir(parents=True)
            (home / SAVED).write_text("{}")
            # The fake notes whether the units were still there at each call: the timer must stop before they go.
            (bin_ / "systemctl").write_text('#!/bin/sh\n[ -f "%s/check-files.timer" ] && had=units || had=none\necho "$had $*" >> "%s"\n[ "$2" = show-environment ] && [ "%s" = no ] && exit 1\n'
                                            '[ "$2" = is-active ] && [ "%s" = no ] && exit 3\nexit 0\n' % (units, log, "yes" if systemd else "no", "yes" if active else "no"))
            (bin_ / "systemctl").chmod(0o755)
            done = subprocess.run(["sh", str(RETIRE)], capture_output=True, text=True, env={"HOME": str(home), "PATH": "%s:/usr/bin:/bin" % bin_}, timeout=60)
            self.saved = (home / SAVED).exists()
            self.compiled = sorted(p.name.split(".")[0] for p in cache.iterdir())
            return done, [c for c in log.read_text().splitlines() if "show-environment" not in c], sorted(p.name for p in units.iterdir())

    def test_it_stops_the_timer_before_it_removes_the_units_and_what_the_look_left(self):
        done, calls, left = self.run_retire()
        self.assertEqual((done.returncode, left, self.compiled, self.saved), (0, [], ["other"], False), done.stdout)
        self.assertEqual(calls, ["units --user disable --now check-files.timer", "units --user is-active --quiet check-files.timer", "none --user daemon-reload"])

    def test_it_is_harmless_where_the_units_never_were(self):
        done, _, left = self.run_retire(installed=False)
        self.assertEqual((done.returncode, left), (0, []), done.stdout)

    def test_it_fails_and_keeps_the_units_when_the_timer_will_not_stop(self):
        done, calls, left = self.run_retire(active=True)
        self.assertEqual((done.returncode, left), (1, list(UNITS)))
        self.assertIn("could not stop check-files.timer", done.stdout)
        self.assertNotIn("units --user daemon-reload", calls)

    def test_a_host_with_no_systemd_user_manager_is_a_clean_notice(self):
        done, calls, left = self.run_retire(systemd=False)
        self.assertEqual((done.returncode, calls, left), (0, [], list(UNITS)))


if __name__ == "__main__":
    unittest.main()
