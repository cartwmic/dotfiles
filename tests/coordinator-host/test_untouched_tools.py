"""claims and pr-record read no coordinator state: they use the traces folder (AGENT_TRACES_DIR). They must keep working on a computer that does not run the coordinator,
and must not start asking the resolver, so a remote computer can still record and read a PR's agent record.
"""
import os
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from computer import BIN, ComputerCase  # noqa: E402


class UntouchedTools(ComputerCase):
    def test_neither_tool_calls_the_resolver(self):
        for name in ("claims", "pr-record"):
            with self.subTest(name):
                self.assertNotIn("coordinator-state-dir", (BIN / ("executable_" + name)).read_text())

    def test_they_run_on_a_remote_computer_and_leave_no_refusal(self):
        c = self.computer("remote")
        checkout = c.tmp / "checkout"   # the coordinator checkout these two commands run their script from: stand-in scripts that say they ran
        (checkout / "src" / "claims").mkdir(parents=True)
        (checkout / "scripts").mkdir()
        (checkout / "src" / "claims" / "cli.ts").write_text('console.log("claims ran");\n')
        (checkout / "scripts" / "pr-record.ts").write_text('console.log("pr-record ran");\n')
        for name in ("claims", "pr-record"):
            (c.bin / name).symlink_to(BIN / ("executable_" + name))
        for name in ("claims", "pr-record"):
            with self.subTest(name):
                r = c.run([name], COORDINATOR_REPO=str(checkout), PATH=str(c.bin) + ":" + os.path.dirname(shutil.which("node")) + ":/usr/bin:/bin")
                self.assertEqual((r.returncode, r.stdout.strip()), (0, name + " ran"), r.stderr)
        self.assertEqual(c.guard_records(), [])


if __name__ == "__main__":
    unittest.main()
