"""Keep a shell child alive and observe its exit through EOF, including after its parent dies."""
import os
import select
import shlex

from fake_clock import Hold


class HeldChild:
    def __init__(self, test, root):
        self.test = test
        status = root / "child-status"
        os.mkfifo(status)
        self.fd = os.open(status, os.O_RDONLY | os.O_NONBLOCK)
        test.addCleanup(os.close, self.fd)
        gate = Hold(root / "release-child")
        test.addCleanup(gate.close)
        test.addCleanup(gate.release)
        self.command = f"(exec 3>{shlex.quote(str(status))}; printf x >&3; {gate.cmd})"

    def wait_started(self):
        self.test.assertTrue(select.select([self.fd], [], [], 10)[0], "child never started")
        self.test.assertEqual(os.read(self.fd, 1), b"x")

    def assert_gone(self):
        self.test.assertTrue(select.select([self.fd], [], [], 5)[0], "child survived cancellation")
        self.test.assertEqual(os.read(self.fd, 1), b"")
