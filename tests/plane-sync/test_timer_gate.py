"""plane-sync timer: what the service runs, the timer schedule, the planeSync.sources setting and what the loader does (real chezmoi on this source).

The service is rendered for the default and for narrowed source lists; the loader is rendered on and off; the header of the loader carries the sources so a change of
the setting reruns it. `systemd-analyze --user verify` checks the unit when that tool exists.
Run directly: python3 tests/plane-sync/test_timer_gate.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chez  # noqa: E402
from chez import LOADER, SERVICE, TIMER, chezmoi  # noqa: E402

LINUX = sys.platform.startswith("linux")


def sources_data(value):
    return {"planeSync": {"sources": value}}


@unittest.skipUnless(LINUX, "the units render with the Linux home layout")
class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = lambda path: path.read_text()
        with ThreadPoolExecutor() as pool:
            jobs = dict(service=pool.submit(chezmoi, "personal", "execute-template", stdin=text(SERVICE)),
                        gh_only=pool.submit(chezmoi, "personal", "execute-template", data=sources_data("github"), stdin=text(SERVICE)),
                        listed=pool.submit(chezmoi, "personal", "execute-template", data=sources_data(["knowledge", "github"]), stdin=text(SERVICE)),
                        only_retired=pool.submit(chezmoi, "personal", "execute-template", data=sources_data("knowledge"), stdin=text(SERVICE)),
                        spaced=pool.submit(chezmoi, "personal", "execute-template", data=sources_data(" ticktick , github "), stdin=text(SERVICE)),
                        bad=pool.submit(chezmoi, "personal", "execute-template", data=sources_data("github,jira"), stdin=text(SERVICE)),
                        blank=pool.submit(chezmoi, "personal", "execute-template", data=sources_data(""), stdin=text(SERVICE)),
                        on=pool.submit(chezmoi, "personal", "execute-template", data={"planeSync": {"enabled": "true"}}, stdin=text(LOADER)),
                        off=pool.submit(chezmoi, "personal", "execute-template", data={"planeSync": {"enabled": "false"}}, stdin=text(LOADER)),
                        narrowed=pool.submit(chezmoi, "personal", "execute-template", data=sources_data("github"), stdin=text(LOADER)),
                        default_loader=pool.submit(chezmoi, "personal", "execute-template", stdin=text(LOADER)))
            cls.got = {k: v.result() for k, v in jobs.items()}

    def exec_line(self, key):
        r = self.got[key]
        self.assertEqual(r.returncode, 0, r.stderr)
        return next(l for l in r.stdout.splitlines() if l.startswith("ExecStart="))

    def test_the_default_runs_every_shipped_source_scheduled_and_the_unit_is_a_bounded_oneshot(self):
        self.assertEqual(self.exec_line("service"), "ExecStart=%h/.local/bin/plane-sync all --scheduled --sources github,ticktick")
        out = self.got["service"].stdout
        for line in ("Type=oneshot", "TimeoutStartSec=840", "Nice=10", "Environment=GIT_TERMINAL_PROMPT=0"):
            self.assertIn(line, out)
        path = next(l for l in out.splitlines() if l.startswith("Environment=PATH="))
        self.assertTrue(path.startswith("Environment=PATH=") and ".local/share/gh-wrapper/bin:" in path and ".local/share/op-shim:" in path)
        self.assertLess(path.index("gh-wrapper"), path.index("/usr/bin"), "the gh wrapper is found before a plain gh")

    def test_a_narrowed_list_is_validated_ordered_and_rendered(self):
        self.assertTrue(self.exec_line("gh_only").endswith("--sources github"))
        self.assertTrue(self.exec_line("listed").endswith("--sources github"), "the retired knowledge source is tolerated and dropped")
        self.assertTrue(self.exec_line("only_retired").endswith("--sources github,ticktick"), "a value of only the retired source means the default")
        self.assertTrue(self.exec_line("spaced").endswith("--sources ticktick,github") or self.exec_line("spaced").endswith("--sources github,ticktick"))
        self.assertTrue(self.exec_line("blank").endswith("--sources github,ticktick"), "empty means the default")
        r = self.got["bad"]
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('planeSync.sources has "jira"', r.stderr)

    def test_the_loader_installs_and_starts_the_timer_when_on_and_removes_it_when_off(self):
        on, off = self.got["on"].stdout, self.got["off"].stdout
        self.assertIn("systemctl --user enable plane-sync.timer", on)
        self.assertIn("systemctl --user restart plane-sync.timer", on)
        self.assertNotIn("disable --now", on)
        self.assertIn("disable --now plane-sync.timer", off)
        self.assertIn('rm -f "$dir/plane-sync.service" "$dir/plane-sync.timer"', off)
        self.assertNotIn("restart plane-sync.timer", off)

    def test_the_loader_header_carries_the_sources_so_a_change_reruns_it(self):
        self.assertIn("# planeSync.sources: github,ticktick\n", self.got["default_loader"].stdout)
        self.assertIn("# planeSync.sources: github\n", self.got["narrowed"].stdout)
        self.assertNotEqual(self.got["default_loader"].stdout, self.got["narrowed"].stdout)

    def test_the_loader_is_a_posix_script_that_parses(self):
        for key in ("on", "off"):
            r = subprocess.run(["sh", "-n"], input=self.got[key].stdout, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.got["on"].stdout.startswith("#!/bin/sh"))

    def test_the_timer_is_every_fifteen_minutes_persistent_and_a_little_late(self):
        t = TIMER.read_text()
        self.assertIn("OnCalendar=*:0/15", t)
        self.assertIn("Persistent=true", t)
        self.assertIn("RandomizedDelaySec=60", t)
        self.assertIn("WantedBy=timers.target", t)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is not installed")
    def test_systemd_accepts_the_rendered_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = Path(tmp) / "plane-sync.service"
            service.write_text(self.got["service"].stdout.replace("%h", tmp))
            shutil.copy(TIMER, Path(tmp) / "plane-sync.timer")
            fake = Path(tmp) / ".local/bin"
            fake.mkdir(parents=True)
            (fake / "plane-sync").write_text("#!/bin/sh\n")
            (fake / "plane-sync").chmod(0o755)
            runtime = Path(tmp) / "run"
            runtime.mkdir(mode=0o700)
            r = subprocess.run(["systemd-analyze", "--user", "verify", str(service), str(Path(tmp) / "plane-sync.timer")], capture_output=True, text=True, env=dict(os.environ, XDG_RUNTIME_DIR=str(runtime)))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            # systemd exits 0 for a line it ignores (an unknown key, a bad value), so any line that names our units is a complaint.
            self.assertEqual([l for l in (r.stdout + r.stderr).splitlines() if "plane-sync" in l], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
