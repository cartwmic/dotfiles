"""The cost reports retired on 2026-12-22 (the `session-cost` command, its daily timer, the Monday token audit) leave every personal machine, and their data stays.

The timer is stopped by a one-shot script before its units go; every other file goes through `.chezmoiremove`, one by one. The real chezmoi applies the real
source to a throwaway home, and the script runs against a fake systemctl: nothing touches the real systemd.

    python3 -m unittest discover -s tests/cost-reports-retired -v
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

RETIRE = REPO / "run_onchange_after_86_retire_session_cost_timer.sh"
RETIRE_DEST = "86_retire_session_cost_timer.sh"
UNITS = ("session-cost.service", "session-cost.timer")
CODE, AUDIT = ".local/share/token-efficiency/", ".local/share/steward-checks/audit-1116/"
# What an earlier apply installed (the Linux hosts had all of it, a personal Mac only the audit).
RETIRED = (".local/bin/session-cost",
           *(CODE + n for n in ("README.md", "analyze.py", "baseline-linux-era.md", "collect.py", "rereads.py", "session_cost.py", "workstreams.py")),
           *(AUDIT + n for n in ("README.md", "lead_rule.py", "A-spend-map/spend_map.py", "B-rework/rework_analysis.py", "B-rework/rework_common.py", "B-rework/rework_run.py",
                                 "B-rework/rework_scan.py", "C-time/scan_transcripts.py", "C-time/t3_snapshot.py", "C-time/time_map.py", "D-instructions/compliance_grep.py",
                                 "D-instructions/fixed_cost_from_requests.py", "D-instructions/instruction_load.py", "D-instructions/session_start_cost.py")))
# What the reports collected or a person left beside them, and the checks that stay.
DATA = (".local/state/token-efficiency/usage.db", ".local/state/token-efficiency/log.jsonl", ".local/share/token-efficiency-snapshots/2026-12-06.json",
        ".local/state/agent-ops/landing-log-copy.jsonl", CODE + "notes-by-hand.md", AUDIT + "out/result.json")
NAMES = re.compile(r"session-cost|session_cost|share/token-efficiency|audit-1116|retro-token-audit|token[-_]refresh|sessionCost|standing-cost|STANDING_SESSION_COST")
# The places that may still name them: what retires them, this test, and records of the past.
MAY_NAME = {".chezmoiignore", ".chezmoiremove", RETIRE.name, "docs/profiles.md", "tests/README.md", "tests/cost-reports-retired/test_retired.py",
            "tests/auditing-obligations/test_standing.py", "tests/golden-effects/work-mac.jsonl", "dot_local/share/agent-harness/agent_check/gold/intent-preservation.jsonl",
            # In a comment only: an edit would make the next apply load the backup timers again.
            "run_onchange_after_95_mac_backup_systemd.sh.tmpl",
            # In words only (a docstring, a table row): these also ship to the work computer, so their text changes on its own.
            *("dot_local/share/agent-harness/" + n for n in ("README.md.tmpl", "hooks/refuse_pattern_kill.py", "canonical/skills/auditing-obligations/SKILL.md.tmpl",
                                                            "canonical/skills/auditing-obligations/scripts/thread_seats.py"))}


def chezmoi(tmp, home, data, *args, stdin=None, override=None):
    config = Path(tmp) / "chezmoi.yaml"
    config.write_text(json.dumps({"data": data}))
    extra = ["--override-data", json.dumps(override)] if override else []
    return subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(config), "--config-format", "yaml", "--destination", str(home), "--persistent-state",
                           str(Path(tmp) / "state.boltdb"), "--no-tty", "--force", *extra, *args], input=stdin, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class AppliedHome(unittest.TestCase):
    """One real apply of the whole source over a home that an earlier apply filled."""

    def apply(self, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        for name in RETIRED + DATA:
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).write_text("x")
        run = chezmoi(tmp.name, home, data, "apply", "--exclude=scripts,externals")
        self.assertEqual(run.returncode, 0, run.stderr)
        return home

    def check(self, home):
        self.assertEqual([n for n in RETIRED if (home / n).exists()], [])
        self.assertEqual([n for n in DATA if (home / n).exists()], list(DATA))
        self.assertIsNone(shutil.which("session-cost", path=str(home / ".local/bin")))       # the example: the command is not found
        self.assertTrue((home / ".local/share/steward-checks/burn-check.ts").is_file())      # the limit warnings stay

    @unittest.skipUnless(sys.platform.startswith("linux"), "the desktop and the pod are Linux")
    def test_the_desktop_loses_the_reports_and_keeps_the_data(self):
        home = self.apply(dict(data_for("personal"), profile="personal"))
        self.check(home)
        self.assertTrue((home / ".config/systemd/user/landing-log-copy.timer").is_file())    # the step that hung on the old timer

    @unittest.skipUnless(sys.platform.startswith("linux"), "the desktop and the pod are Linux")
    def test_the_agent_host_loses_the_reports_and_keeps_the_data(self):
        home = self.apply({"profile": "personal", "container": {"enabled": True}})
        self.check(home)
        self.assertFalse((home / ".config/systemd").exists())


class SourceTest(unittest.TestCase):
    def test_only_the_retirement_and_records_of_the_past_name_the_reports(self):
        files = subprocess.run(["git", "-C", str(REPO), "ls-files", "-co", "--exclude-standard", "-z"], capture_output=True, text=True)
        if files.returncode != 0:
            self.skipTest("no git checkout to list")
        hits = set()
        for name in filter(None, files.stdout.split("\0")):
            path = REPO / name
            if NAMES.search(name):
                hits.update([name] if path.exists() else [])
            elif path.is_file() and not path.is_symlink() and NAMES.search(path.read_bytes().decode("utf-8", "replace")):
                hits.add(name)
        self.assertEqual(sorted(hits - MAY_NAME), [])


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class GateTest(unittest.TestCase):
    def ignored(self, profile="personal", os_name="linux", installed=False):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "dest"
            (home / ".config/systemd/user").mkdir(parents=True)
            if installed:
                (home / ".config/systemd/user/session-cost.timer").write_text("")
            run = chezmoi(tmp, home, {}, "execute-template", stdin=(REPO / ".chezmoiignore").read_text(), override={"profile": profile, "chezmoi": {"os": os_name}})
        self.assertEqual(run.returncode, 0, run.stderr)
        return RETIRE_DEST in {line.strip() for line in run.stdout.splitlines()}

    def test_the_script_runs_only_on_a_linux_host_that_still_has_the_timer(self):
        self.assertFalse(self.ignored(installed=True))
        self.assertTrue(self.ignored(installed=False))
        for profile, os_name in (("personal", "darwin"), ("axon-work-computer", "darwin"), ("termux", "android")):
            with self.subTest(profile=profile, os=os_name):
                self.assertTrue(self.ignored(profile, os_name, installed=True))


@unittest.skipUnless(sys.platform.startswith("linux"), "the script leaves every other system alone")
class RetireTest(unittest.TestCase):
    def run_retire(self, installed=True, active=False, systemd=True, left_in_code=()):
        with tempfile.TemporaryDirectory() as tmp:
            home, bin_, log = Path(tmp) / "home", Path(tmp) / "bin", Path(tmp) / "calls"
            units = home / ".config/systemd/user"
            units.mkdir(parents=True)
            bin_.mkdir()
            for name in UNITS if installed else ():
                (units / name).write_text("")
            for name in left_in_code:
                (home / CODE / name).parent.mkdir(parents=True, exist_ok=True)
                (home / CODE / name).write_text("x")
            # The fake notes whether the units were still there at each call: the timer must stop before they go.
            (bin_ / "systemctl").write_text('#!/bin/sh\n[ -f "%s/session-cost.timer" ] && had=units || had=none\necho "$had $*" >> "%s"\n[ "$2" = show-environment ] && [ "%s" = no ] && exit 1\n'
                                            '[ "$2" = is-active ] && [ "%s" = no ] && exit 3\nexit 0\n' % (units, log, "yes" if systemd else "no", "yes" if active else "no"))
            (bin_ / "systemctl").chmod(0o755)
            done = subprocess.run(["sh", str(RETIRE)], capture_output=True, text=True, env={"HOME": str(home), "PATH": "%s:/usr/bin:/bin" % bin_})
            self.left_of_code = sorted(p.name for p in (home / CODE).iterdir()) if (home / CODE).exists() else None
            return done, [c for c in log.read_text().splitlines() if "show-environment" not in c], sorted(p.name for p in units.iterdir())

    def code_left(self, names):
        self.assertEqual(self.run_retire(left_in_code=names)[0].returncode, 0)
        return self.left_of_code

    def test_it_clears_the_bytecode_and_an_empty_folder_but_no_other_file(self):
        with self.subTest("only bytecode"):
            self.assertEqual(self.code_left(["__pycache__/collect.cpython-314.pyc"]), None)
        with self.subTest("and a file a person left"):
            self.assertEqual(self.code_left(["__pycache__/collect.cpython-314.pyc", "notes-by-hand.md"]), ["notes-by-hand.md"])

    def test_it_stops_and_disables_the_timer_before_it_removes_the_units(self):
        done, calls, left = self.run_retire()
        self.assertEqual((done.returncode, left), (0, []), done.stdout)
        self.assertEqual(calls, ["units --user disable --now session-cost.timer", "units --user is-active --quiet session-cost.timer", "none --user daemon-reload"])

    def test_it_is_harmless_where_the_units_never_were(self):
        done, _, left = self.run_retire(installed=False)
        self.assertEqual((done.returncode, left), (0, []), done.stdout)

    def test_it_fails_and_keeps_the_units_when_the_timer_will_not_stop(self):
        done, calls, left = self.run_retire(active=True)
        self.assertEqual((done.returncode, left), (1, list(UNITS)))
        self.assertIn("could not stop session-cost.timer", done.stdout)
        self.assertNotIn("units --user daemon-reload", calls)

    def test_a_host_with_no_systemd_user_manager_is_a_clean_notice(self):
        done, calls, left = self.run_retire(systemd=False)
        self.assertEqual((done.returncode, calls, left), (0, [], list(UNITS)))


if __name__ == "__main__":
    unittest.main()
