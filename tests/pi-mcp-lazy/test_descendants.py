"""descendants(): the stand-in's walk of the process table must never mistake "could not read it" for "no children".

Two readers: /proc on Linux (no process, no timeout) and `ps` where /proc is absent (macOS). PI_MCP_LAZY_NO_PROC=1 forces the ps
reader so it is tested on Linux too. A stand-in `ps` first on PATH plants a slow, failing or flaky listing.
"""
import importlib.machinery
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import Env, IdleClock, STANDIN, Session, procs, text_of, wait_until, write_copy

PYTREE = ("import subprocess,sys,signal\n"
          "subprocess.Popen([sys.executable,'-c','import signal;signal.pause()'])\n"
          "signal.pause()\n")  # a child that has one child of its own


def load_standin():
    loader = importlib.machinery.SourceFileLoader("pi_mcp_lazy_under_test", STANDIN)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class DescendantsBase(unittest.TestCase):
    def setUp(self):
        self.mod = load_standin()
        self.tmp = Path(tempfile.mkdtemp(prefix="pml-desc-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.real_ps = shutil.which("ps")

    def stub_ps(self, body):
        """A directory holding a `ps` that runs `body` (sh); returns the PATH that puts it first."""
        d = self.tmp / "bin"
        d.mkdir(exist_ok=True)
        f = d / "ps"
        f.write_text("#!/bin/sh\nREAL=%s\n%s\n" % (self.real_ps, body))
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
        return str(d) + os.pathsep + os.environ["PATH"]

    def tree(self):
        """Start a process with one child of its own; returns its pid once the child exists."""
        p = subprocess.Popen([sys.executable, "-c", PYTREE], start_new_session=True)  # own group: cleanup signals the group, never a pid the code under test returned
        self.addCleanup(self.reap, p)
        self.assertTrue(wait_until(lambda: len(self.mod.descendants([p.pid]) or []) == 1, timeout=15), "grandchild never appeared")
        return p.pid

    def reap(self, p):
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
        p.wait()


@unittest.skipUnless(os.path.isdir("/proc/self"), "the /proc reader needs /proc")
class ProcReaderTests(DescendantsBase):
    def test_finds_children_and_grandchildren(self):
        root = self.tree()
        child = self.mod.descendants([root])
        self.assertEqual(len(child), 1)
        below_me = self.mod.descendants(os.getpid())  # an int root is accepted
        self.assertIn(root, below_me)
        self.assertIn(child[0], below_me)  # two levels below this process

    def test_never_starts_a_process(self):
        root = self.tree()
        marker = self.tmp / "ps-ran"
        path = self.stub_ps('touch %s\nexec "$REAL" "$@"' % marker)
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(len(self.mod.descendants([root])), 1)
        self.assertFalse(marker.exists(), "the /proc reader ran ps")

    def test_process_name_with_spaces_and_brackets(self):
        weird = self.tmp / "we ) ird (n 1 2"
        shutil.copy(shutil.which("sleep"), weird)
        p = subprocess.Popen([str(weird), "120"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertTrue(wait_until(lambda: p.pid in self.mod.descendants([os.getpid()]), timeout=10),
                        "a process whose name holds ')' was not found below its parent")

    def test_a_pid_that_vanishes_mid_walk_is_skipped(self):
        root = self.tree()
        real = os.listdir
        with mock.patch("os.listdir", lambda d: real(d) + ["2147483646"] if d == "/proc" else real(d)):
            self.assertEqual(len(self.mod.descendants([root])), 1)


class PsReaderTests(DescendantsBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"PI_MCP_LAZY_NO_PROC": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_finds_children_and_grandchildren(self):
        root = self.tree()
        child = self.mod.descendants([root])
        self.assertEqual(len(child), 1)
        below_me = self.mod.descendants([os.getpid()])
        self.assertIn(root, below_me)
        self.assertIn(child[0], below_me)  # two levels below this process

    def test_matches_the_proc_reader(self):
        if not os.path.isdir("/proc/self"):
            self.skipTest("no /proc to compare with")
        root = self.tree()
        via_ps = sorted(self.mod.descendants([os.getpid()]))
        with mock.patch.dict(os.environ, {"PI_MCP_LAZY_NO_PROC": ""}):
            via_proc = sorted(self.mod.descendants([os.getpid()]))
        self.assertIn(root, via_ps)
        # the ps listing also holds the ps itself (a child of this process); /proc, read by this process, has no such child
        self.assertLessEqual(set(via_proc), set(via_ps))
        self.assertLessEqual(len(set(via_ps) - set(via_proc)), 1)

    def test_a_slow_ps_is_waited_for_not_given_up_on(self):
        root = self.tree()
        # real-clock: The fallback must wait for a real slow process listing rather than abandon the walk.
        path = self.stub_ps('sleep 1\nexec "$REAL" "$@"')
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(len(self.mod.descendants([root])), 1)

    def test_a_failed_listing_is_retried(self):
        root = self.tree()
        count = self.tmp / "count"
        path = self.stub_ps('echo x >>%s\n[ "$(wc -l <%s)" -le 2 ] && exit 1\nexec "$REAL" "$@"' % (count, count))
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(len(self.mod.descendants([root])), 1)
        self.assertEqual(len(count.read_text().split()), 3)

    def test_a_listing_that_never_works_is_unknown_not_empty(self):
        root = self.tree()
        with mock.patch.dict(os.environ, {"PATH": self.stub_ps("exit 1")}):
            self.assertIsNone(self.mod.descendants([root]))
        with mock.patch.dict(os.environ, {"PATH": self.tmp.as_posix() + "/nowhere"}):  # no ps at all
            self.assertIsNone(self.mod.descendants([root]))


class SweepFailureTests(DescendantsBase):
    def test_an_unreadable_table_leaves_the_tree_alone_and_is_reported(self):
        lazy = self.mod.Child.__new__(self.mod.Child)
        lazy.proc = mock.Mock(pid=1234)
        lazy.tree = {5, 6}
        lazy.sweep_failed = False
        with mock.patch.object(self.mod, "descendants", return_value=None), mock.patch("sys.stderr") as err:
            self.assertEqual(lazy.sweep(), set())
        self.assertTrue(lazy.sweep_failed)
        self.assertEqual(lazy.tree, {5, 6})
        self.assertIn("could not list processes", "".join(c.args[0] for c in err.write.call_args_list))


class StopWithSlowPsTests(unittest.TestCase):
    """Through the real stand-in: a SIGTERM-ignoring server and grandchild must be gone after the idle stop even when ps is slow."""

    def setUp(self):
        self.e = Env()
        self.addCleanup(self.e.cleanup)
        d = self.e.tmp / "bin"
        d.mkdir()
        f = d / "ps"
        # real-clock: Delay the real process listing during cleanup to expose surviving helpers.
        f.write_text('#!/bin/sh\nsleep 1\nexec %s "$@"\n' % shutil.which("ps"))
        f.chmod(0o755)
        self.path = str(d) + os.pathsep + os.environ["PATH"]

    def run_case(self, **extra):
        write_copy(self.e.state, "fake", self.e.key("--grandchild", "--ignore-term"))
        clock = IdleClock(self.e)
        s = Session(self.e, "fake", 1, "--grandchild", "--ignore-term", extra_env=dict(PATH=self.path, **clock.env(), **extra))
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertEqual(len(procs(self.e.marker)), 2)
        clock.advance(1)
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=30),
                        "a helper survived the idle stop with a slow ps: %r" % procs(self.e.marker))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_proc_reader(self):
        self.run_case()

    def test_ps_reader(self):
        self.run_case(PI_MCP_LAZY_NO_PROC="1")


if __name__ == "__main__":
    unittest.main()
