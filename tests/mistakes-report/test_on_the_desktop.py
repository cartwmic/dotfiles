"""The report runs on the desktop since 2026-12-23: it counts that machine's own logs, and the daily copy of the landing log to the agent host is gone.

The installed command runs under a scratch home; the real chezmoi applies the real source to throwaway homes. All data is invented and nothing reaches the agent host.
Run: python3 tests/mistakes-report/test_on_the_desktop.py
"""
import html as htmllib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import data_for  # noqa: E402

COPIER = ".local/share/mistakes-report/copy_landing_log.py"
UNITS = (".config/systemd/user/landing-log-copy.service", ".config/systemd/user/landing-log-copy.timer")
COUNTS = {"days": 7, "from": "2026-11-08T08:00", "to": "2026-11-15T08:00", "logs": {}, "missing": ["landings"], "failed": {}, "refused": {}, "small_models": {}, "scheduled": {}, "landed": 0, "landings_refused": 0,
          "t3_runs": {"lead": {"completed": 2, "failed": 1}}, "failed_tool_calls": 0}        # what steward-checks/count_days.py prints on another computer
DATA = (".local/state/agent-ops/landing-log-copy.jsonl", ".local/state/coordinator/actions.jsonl", "omarchy-state/coordinator/actions.jsonl", ".local/state/mistakes-report/page-id")
NAMES = re.compile(r"landing[-_]log[-_]copy|copy_landing_log")
# What may still name it: what removes it, this test, and the test that keeps its run log as data.
MAY_NAME = {".chezmoiremove", "tests/mistakes-report/test_on_the_desktop.py", "tests/cost-reports-retired/test_retired.py"}


@unittest.skipUnless(sys.platform.startswith("linux"), "the report is installed on Linux only")
class ThePage(unittest.TestCase):
    def test_it_counts_the_desktops_refused_actions_says_so_at_its_top_and_names_no_log_as_missing(self):
        now = datetime.now(timezone.utc)

        def ago(minutes):
            return (now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        landing = dict(action="land", run="r1", change_id="c1", repo="o/app", prs=[7], duration_ms=0)
        logs = {
            "coordinator/actions.jsonl": [dict(landing, ts=ago(50), stage="load", outcome="ok"), dict(landing, ts=ago(30), stage="result", outcome="merged", merge_sha="c" * 40),
                                          *(dict(landing, ts=ago(20), action="caused-by", stage="after-merge", pr=pr, **said) for pr, said in ((7, dict(outcome="fault", cause="o/app#3", named=True)), (8, dict(outcome="fault", cause="o/app#4", named=False)), (9, dict(outcome="missing"))))],
            "agent-harness/guard.jsonl": [dict(ts=ago(m), action="refuse", rule="stash", tool="Bash") for m in (10, 20, 30)],
            "agent-ops/agent-check.jsonl": [dict(utc=ago(9), action="stop", rule="made-up-rule", outcome="pass", cost_usd=0.01, mode="once")],
            "agent-ops/agent-check-utility.jsonl": [{"ts": ago(9), "action": "utility-sample", "rule": "made-up-rule", "sampled": 0, "upheld_rate": None, "cost_usd": 0, "window_days": 7, "unmatched": 0, "errors": 0}],
            "public-text-check/log.jsonl": [dict(utc=ago(9), outcome="pass")],
            "agent-ops/workflows.jsonl": [dict(utc=ago(5), workflow="watchdog-hourly")],
        }
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state, share = home / ".local/state", home / ".local/share"
            for name, rows in logs.items():
                (state / name).parent.mkdir(parents=True, exist_ok=True)
                (state / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
            review = share / "agent-traces/emitted/review/app#1/findings.jsonl"
            review.parent.mkdir(parents=True)
            review.write_text('{"event": "round", "at": "%s", "item": "app#1", "round": 1}\n' % ago(60 * 24 * 60))     # nothing here needs a class, so no model is called
            reader = share / "agent-harness/workflow_clients/fleet_sources.py"
            reader.parent.mkdir(parents=True)
            shutil.copy(REPO / "dot_local/share/agent-harness/workflow_clients/fleet_sources.py", reader)
            shutil.copytree(REPO / "dot_local/share/mistakes-report", share / "mistakes-report", ignore=shutil.ignore_patterns("__pycache__"))
            command = home / ".local/bin/mistakes-report"
            command.parent.mkdir(parents=True)
            shutil.copy(REPO / "dot_local/bin/executable_mistakes-report", command)
            done = subprocess.run(["sh", str(command), "--no-publish", "--computers", "Read: omarchy (this computer), one. Not read: two (<why>).",
                                   "--others", json.dumps([{"name": "one", "counts": COUNTS}, {"name": "two", "notRead": "<why>"}])], env={"HOME": tmp, "PATH": os.environ["PATH"], "STEWARD_HOSTNAME": "omarchy"}, capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            page = htmllib.unescape(re.sub(r"<[^>]+>", " ", (state / "mistakes-report/page.html").read_text()))
            record = json.loads((state / "mistakes-report/runs.jsonl").read_text().splitlines()[-1])
        top = page[:page.index("How the process did")]
        self.assertRegex(top, r"The detailed figures on this page are of omarchy only; the other computers have a small table each\.\s+Read: omarchy \(this computer\), one\. Not read: two \(<why>\)\.")
        self.assertRegex(page, r"The other computers\s.*\sone\s.*\sT3 runs\s+3, of which 1 failed\s.*\stwo\s+Not read: <why>\.")
        words = " ".join(page.split())
        for row in ("Faults that got past review merged repairs that name the change that brought the fault in 2 ", "— a reviewer had named it as the repair says 1 ",
                    "Repairs that do not say which change caused the fault merged fixes with no “Caused by” line in the description, or with one that cannot be read 1 "):      # on one page with the tables of the other computers
            self.assertIn(row, words)
        self.assertRegex(page, r"stash\s+3\s")
        self.assertEqual((record["logs_missing"], record["logs_old"]), ([], []))
        for words in ("not copied", "last copied", "the pod"):
            self.assertNotIn(words, page)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
@unittest.skipUnless(sys.platform.startswith("linux"), "the desktop and the agent host are Linux")
class TheCopyIsGone(unittest.TestCase):
    """One real apply over a home that an earlier apply filled. The desktop had the two units and the script, the agent host only the script."""

    def apply(self, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home, config = Path(tmp.name) / "home", Path(tmp.name) / "chezmoi.yaml"
        for name in (COPIER, *UNITS, *DATA):
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).write_text("x")
        config.write_text(json.dumps({"data": data}))
        done = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(config), "--config-format", "yaml", "--destination", str(home), "--persistent-state",
                               str(Path(tmp.name) / "state.boltdb"), "--no-tty", "--force", "apply", "--exclude=scripts,externals"], capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([n for n in DATA if (home / n).read_text() != "x"], [])
        self.assertTrue((home / ".local/share/mistakes-report/mistakes_report.py").is_file())       # the report itself stays on both, so one revert moves it back
        return home

    def test_the_desktop_loses_the_timer_and_the_script_and_no_data(self):
        home = self.apply(dict(data_for("personal"), profile="personal"))
        self.assertEqual([n for n in (COPIER, *UNITS) if (home / n).exists()], [])

    def test_the_agent_host_loses_the_script_and_no_data(self):
        home = self.apply({"profile": "personal", "container": {"enabled": True}})
        self.assertFalse((home / COPIER).exists())


class TheSource(unittest.TestCase):
    def test_no_unit_script_or_approval_row_of_the_copy_is_left(self):
        files = subprocess.run(["git", "-C", str(REPO), "ls-files", "-co", "--exclude-standard", "-z"], capture_output=True, text=True)
        if files.returncode != 0:
            self.skipTest("no git checkout to list")
        present = [n for n in filter(None, files.stdout.split("\0")) if (REPO / n).is_file() and not (REPO / n).is_symlink()]
        named = {n for n in present if NAMES.search(n) or NAMES.search((REPO / n).read_bytes().decode("utf-8", "replace"))}
        self.assertEqual(sorted(named - MAY_NAME), [])


if __name__ == "__main__":
    unittest.main()
