"""plane-sync leaves a record that survives the terminal (design principle 14), proved with `log-probe --expect` for each path.

log-probe runs the command in a scratch HOME and passes only when a file the run created holds a JSON line that matches. plane-sync's log lands in that scratch HOME
($XDG_STATE_HOME/agent-ops/plane-sync.jsonl), so the probes leave the real log alone. The fakes (Plane, gh) are the ones the other tests use.
Covers plane_sync_cli and plane_sync_runlog. Run directly: python3 tests/plane-sync/test_log_probe.py
"""
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import SCRIPT, Env, gh_issue  # noqa: E402

PROBE = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/bin/executable_log-probe"
SCRATCH = ("HOME", "XDG_STATE_HOME", "PLANE_SYNC_LOG", "PLANE_SYNC_LOCK")   # log-probe points these at its own folder


class Probe(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.addCleanup(lambda: self.e.close())
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": [gh_issue(1, "One", repo="o/r")]}]
        self.e.gh.save()
        self.state = self.e.dir / "probe-state"

    def probe(self, expect, *args, **env):
        merged = {k: v for k, v in self.e.env(**env).items() if k not in SCRATCH}
        cmd = [sys.executable, str(PROBE), "--expect", expect]
        for key, value in sorted(merged.items()):
            if key != "PATH":
                cmd += ["--env", "%s=%s" % (key, value)]
        cmd += ["--", sys.executable, "-I", str(SCRIPT), *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=dict(merged, XDG_STATE_HOME=str(self.state)))

    def passes(self, expect, *args, **env):
        r = self.probe(expect, *args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("agent-ops/plane-sync.jsonl", r.stdout)

    def test_check_writes_an_ok_line_with_its_drift_counts(self):
        self.assertEqual(self.e.run("github")[0], 0)   # a first sync, so there is nothing to find
        self.passes(r'"command": "check".*"outcome": "ok".*"drift": \{', "check")

    def test_a_dry_run_says_so_in_its_line(self):
        self.passes(r'"command": "github".*"dry_run": true.*"outcome": "ok"', "github", "--dry-run")

    def test_a_refused_call_still_leaves_a_refused_line(self):
        self.passes(r'"outcome": "refused".*"error_class": "usage"', "github", "--bogus")

    def test_a_scheduled_all_run_writes_the_parts_and_the_scheduled_flag(self):
        self.passes(r'"command": "all".*"scheduled": true.*"parts": \{"github": \{"outcome": "ok"', "all", "--scheduled", "--sources", "github")

    def test_a_disabled_row_leaves_a_skipped_disabled_line(self):
        self.e.approvals.write_text("schedules:\n  plane-sync:\n    enabled: false\n")
        self.passes(r'"outcome": "skipped-disabled"', "all", "--scheduled", "--sources", "github")

    def test_a_failed_source_leaves_its_error_class(self):
        self.e.plane.projects.pop("GH")
        self.passes(r'"outcome": "failed".*"error_class": "project-missing"', "github")


if __name__ == "__main__":
    unittest.main(verbosity=2)
