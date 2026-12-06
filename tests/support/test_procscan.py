"""procscan finds and signals what `pkill -f` and `ps axeww` do, on real processes."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import procscan  # noqa: E402

SLEEP = "import signal, sys; sys.stdout.write('ready\\n'); sys.stdout.flush(); signal.pause()"   # waits for a signal, not for a clock


@unittest.skipUnless(os.path.isdir("/proc/self") and shutil.which("pkill") and shutil.which("ps"), "needs /proc, pkill and ps")
class ProcScanTests(unittest.TestCase):
    def setUp(self):
        self.tag = "procscan" + uuid.uuid4().hex[:12]
        self.started = []
        self.addCleanup(self.reap)

    def start(self, *extra, env=None):
        p = subprocess.Popen([sys.executable, "-c", SLEEP, *extra], env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.started.append(p)
        p.stdout.readline()   # wait until execve finishes so /proc/<pid>/cmdline and environ hold the child's args
        p.stdout.close()
        return p

    def reap(self):
        for p in self.started:
            if p.poll() is None:
                p.kill()
            p.wait()

    def test_kill_matching_signals_what_pkill_f_would_and_nothing_else(self):
        mine = [self.start(self.tag + "-a"), self.start("x", self.tag + "-b")]
        other = self.start(self.tag.replace("procscan", "otherscan"))
        self.assertEqual(procscan.kill_matching(self.tag), 2)
        for p in mine:
            self.assertEqual(p.wait(timeout=10), -signal.SIGKILL)
        self.assertIsNone(other.poll())

    def test_kill_matching_uses_the_signal_it_is_given(self):
        p = self.start(self.tag)
        procscan.kill_matching(self.tag, signal.SIGTERM)
        self.assertEqual(p.wait(timeout=10), -signal.SIGTERM)

    def test_kill_matching_with_no_match_does_nothing_and_does_not_signal_itself(self):
        self.assertEqual(procscan.kill_matching(self.tag), 0)

    def test_kill_matching_agrees_with_pkill_on_which_processes_match(self):
        a, b = self.start(self.tag), self.start("else")
        via_pkill = subprocess.run(["pgrep", "-f", self.tag], capture_output=True, text=True).stdout.split()
        self.assertEqual(via_pkill, [str(a.pid)])
        self.assertEqual(procscan.kill_matching(self.tag), 1)
        a.wait(timeout=10)
        self.assertIsNone(b.poll())

    def test_with_environment_finds_the_whole_entry_only(self):
        item = "PROCSCAN_MARK=%s" % self.tag
        has = self.start(env={**os.environ, "PROCSCAN_MARK": self.tag})
        longer = self.start(env={**os.environ, "PROCSCAN_MARK": self.tag + "-longer"})
        none = self.start()
        found = procscan.with_environment(item)
        self.assertEqual(found, [has.pid])
        self.assertNotIn(longer.pid, found)
        self.assertNotIn(none.pid, found)
        ps = subprocess.run(["ps", "axeww", "-o", "pid=,command="], capture_output=True, text=True).stdout
        via_ps = [int(l.split(None, 1)[0]) for l in ps.splitlines() if item in (l.strip().partition(" ")[2] + " ").split(" ")]
        self.assertEqual(sorted(via_ps), sorted(found))


if __name__ == "__main__":
    unittest.main()
