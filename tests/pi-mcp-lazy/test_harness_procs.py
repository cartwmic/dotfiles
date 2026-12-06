"""The process lister the pi-mcp-lazy tests poll (harness.procs) reads /proc instead of starting `ps`, and gives what `ps` gave.

A wait loop calls procs() every 0.1 s, and a `ps` per call cost about 27 ms of CPU in a pod (119 calls in one CI run). These tests hold the /proc reader
to the `ps` reader on real processes, and hold procs() to what the lifecycle tests ask of it: it finds a process that carries the marker, drops the stand-in
itself, and forgets a process that has gone.
"""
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
from harness import _process_lines_proc, _process_lines_ps, procs  # noqa: E402

SLEEP = "import signal, sys; sys.stdout.write('ready\\n'); sys.stdout.flush(); signal.pause()"   # waits for a signal, not for a clock


@unittest.skipUnless(os.path.isdir("/proc/self") and shutil.which("ps"), "needs /proc and ps")
class ProcsReaderTests(unittest.TestCase):
    def setUp(self):
        self.marker = "procstest" + uuid.uuid4().hex[:10]
        self.tmp = Path(tempfile.mkdtemp(prefix="pml-procs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def start(self, *argv, ready=True):
        p = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE if ready else subprocess.DEVNULL,
            stderr=subprocess.PIPE if ready else subprocess.DEVNULL,
            text=True,
        )
        self.addCleanup(self.reap, p)
        if ready:
            line = p.stdout.readline()
            if line != "ready\n":
                raise AssertionError(f"helper failed to start: rc={p.poll()} out={line!r} err={p.stderr.read()!r}")
        return p

    @staticmethod
    def reap(p):
        if p.poll() is None:
            p.kill()
        p.wait()
        for stream in (p.stdout, p.stderr):
            if stream is not None:
                stream.close()

    def marked(self, lines):
        return sorted(line for line in lines if self.marker in line)

    def test_both_readers_list_the_same_process_the_same_way(self):
        p = self.start(sys.executable, "-c", SLEEP, self.marker, "two words", "--flag=1")
        from_proc, from_ps = self.marked(_process_lines_proc()), self.marked(_process_lines_ps())
        self.assertEqual(len(from_proc), 1, from_proc)
        self.assertEqual([line.split(None, 1)[0] for line in from_proc], [str(p.pid)])
        self.assertEqual(from_proc, from_ps)

    def test_procs_finds_a_marked_process_and_forgets_it_when_it_is_gone(self):
        self.assertEqual(procs(self.marker), [])
        p = self.start(sys.executable, "-c", SLEEP, self.marker)
        found = procs(self.marker)
        self.assertEqual([line.split()[0] for line in found], [str(p.pid)])
        p.send_signal(signal.SIGKILL)
        p.wait()
        self.assertEqual(procs(self.marker), [])

    def test_procs_leaves_out_the_stand_in_whose_arguments_carry_the_marker(self):
        stand_in = self.tmp / "executable_pi-mcp-lazy"
        stand_in.write_text(SLEEP + "\n")
        self.start(sys.executable, str(stand_in), self.marker)
        helper = self.start(sys.executable, "-c", SLEEP, self.marker)
        self.assertEqual(len(self.marked(_process_lines_proc())), 2)   # the lister sees both ...
        self.assertEqual([line.split()[0] for line in procs(self.marker)], [str(helper.pid)])   # ... and procs() keeps only the helper

    def test_a_process_that_has_exited_but_is_not_yet_reaped_is_not_listed_by_either_reader(self):
        p = self.start(sys.executable, "-c", "pass", self.marker, ready=False)
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)   # blocks until it has exited and leaves it a zombie
        self.assertEqual(self.marked(_process_lines_proc()), [])
        self.assertEqual(self.marked(_process_lines_ps()), [])
        self.assertEqual(procs(self.marker), [])


if __name__ == "__main__":
    unittest.main()
