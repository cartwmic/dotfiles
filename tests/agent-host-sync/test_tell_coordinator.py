"""tell_coordinator.py, the sender that agent-host-sync and t3-nightly share, with a stand-in `t3` that writes down what it was asked."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("tell_coordinator", ROOT / "dot_local/share/agent-harness/tell_coordinator.py")
sender = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sender)

T3 = """#!/bin/sh
echo "$*" >> "$HOME/calls"
case $3 in
  short) echo 'No thread short. Did you mean `mcp:launch:full`?' >&2; exit 1 ;;
  gone) echo "starting" >&2; echo "t3: not running" >&2; exit 1 ;;
  slow) exec sleep 30 ;;
esac
cat >> "$HOME/messages"
"""


class Send(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.t3 = self.home / "bin/t3"
        self.t3.parent.mkdir()
        self.t3.write_text(T3)
        self.t3.chmod(0o755)
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % self.t3.parent}
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def send(self, thread):
        with mock.patch.dict(os.environ, AGENT_COORDINATOR_THREAD_ID=thread):
            return sender.send(self.home, "two\nlines")

    def text(self, name):
        path = self.home / name
        return path.read_text() if path.exists() else ""

    def test_the_message_arrives_at_the_thread_of_the_environment_or_else_of_the_file(self):
        self.assertEqual(sender.send(self.home, "x"), "no Coordinator thread id")
        saved = self.home / ".local/state/agent-ops/coordinator-thread-id"
        saved.parent.mkdir(parents=True)
        saved.write_text("from-the-file\n")
        self.assertIsNone(sender.send(self.home, "two\nlines"))
        self.assertIsNone(self.send("from-the-environment"))
        self.assertEqual(self.text("calls"), "thread send from-the-file -\nthread send from-the-environment -\n")
        self.assertEqual(self.text("messages"), "two\nlines" * 2)

    def test_the_full_id_that_t3_names_is_tried_once(self):
        self.assertIsNone(self.send("short"))
        self.assertEqual(self.text("calls"), "thread send short -\nthread send mcp:launch:full -\n")
        self.t3.write_text(T3.replace("mcp:launch:full", "gone"))
        self.assertEqual(self.send("short"), "t3 thread: exit 1: t3: not running")
        self.t3.write_text(T3.replace("mcp:launch:full", "short"))
        (self.home / "calls").unlink()
        self.assertIn("Did you mean", self.send("short"))
        self.assertEqual(self.text("calls"), "thread send short -\n")

    def test_a_message_t3_did_not_take_says_why(self):
        self.assertEqual(self.send("gone"), "t3 thread: exit 1: t3: not running")
        with mock.patch.object(sender, "SEND_S", 0.2):
            self.assertIn("t3 thread did not answer in", self.send("slow"))
        self.t3.unlink()
        os.environ["PATH"] = str(self.t3.parent)
        self.assertEqual(self.send("any"), "t3 did not start: No such file or directory")


if __name__ == "__main__":
    unittest.main()
