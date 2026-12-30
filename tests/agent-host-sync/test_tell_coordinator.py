"""tell_coordinator.py, the sender that agent-host-sync and t3-nightly share, with a stand-in `t3` that writes down what it was asked."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

FOLDER = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness"
CALL = """import sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import tell_coordinator
tell_coordinator.SEND_S = float(sys.argv[3])
print(tell_coordinator.send(Path(sys.argv[2]), "two\\nlines"))
"""

T3 = """#!/bin/sh
echo "$*" >> "$HOME/calls"
case $3 in
  short) echo 'No thread short. Did you mean `mcp:launch:full`?' >&2; exit 1 ;;
  gone) echo "starting" >&2; echo "t3: not running" >&2; exit 1 ;;
  # real-clock: exercise the send timeout against a command that stays alive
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

    def send(self, thread="", path="/usr/bin:/bin", seconds=30):
        """What the sender says, asked in a process of its own."""
        env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.t3.parent, path), "AGENT_COORDINATOR_THREAD_ID": thread}
        done = subprocess.run([sys.executable, "-c", CALL, str(FOLDER), str(self.home), str(seconds)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def text(self, name):
        path = self.home / name
        return path.read_text() if path.exists() else ""

    def test_the_message_arrives_at_the_thread_of_the_environment_or_else_of_the_file(self):
        self.assertEqual(self.send(), "no Coordinator thread id")
        saved = self.home / ".local/state/agent-ops/coordinator-thread-id"
        saved.parent.mkdir(parents=True)
        saved.write_text("from-the-file\n")
        self.assertEqual(self.send(), "None")
        self.assertEqual(self.send("from-the-environment"), "None")
        self.assertEqual(self.text("calls"), "thread send from-the-file -\nthread send from-the-environment -\n")
        self.assertEqual(self.text("messages"), "".join("two\nlines\nJob: checks\nSeat: as " + to for to in ("from-the-file", "from-the-environment")))

    def test_the_full_id_that_t3_names_is_tried_once(self):
        self.assertEqual(self.send("short"), "None")
        self.assertEqual(self.text("calls"), "thread send short -\nthread send mcp:launch:full -\n")
        self.t3.write_text(T3.replace("mcp:launch:full", "gone"))
        self.assertEqual(self.send("short"), "t3 thread: exit 1: t3: not running")
        self.t3.write_text(T3.replace("mcp:launch:full", "short"))
        (self.home / "calls").unlink()
        self.assertIn("Did you mean", self.send("short"))
        self.assertEqual(self.text("calls"), "thread send short -\n")

    def test_a_message_t3_did_not_take_says_why(self):
        self.assertEqual(self.send("gone"), "t3 thread: exit 1: t3: not running")
        self.assertIn("t3 thread did not answer in", self.send("slow", seconds=0.2))
        self.t3.unlink()
        self.assertEqual(self.send("any", path=str(self.home)), "t3 did not start: No such file or directory")


if __name__ == "__main__":
    unittest.main()
