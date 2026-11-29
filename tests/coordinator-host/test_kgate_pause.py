"""kgate's pause folder (`brake/` in the coordinator's state folder). On a computer that does not run the coordinator a pause set on the coordinator's computer cannot be seen, and the
folder in this computer's home is an old copy, so a job is refused (exit 69, the command was not run) instead of running with no pause. The subcommands that make no pod are not asked.
The real kgate, rendered for the personal profile by real chezmoi, run as a person runs it.
"""
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from computer import REPO, ComputerCase  # noqa: E402

_dir = tempfile.mkdtemp(prefix="kgate-host-")
SCRIPT = Path(_dir) / "kgate"


def setUpModule():
    (Path(_dir) / "c.yaml").write_text("data:\n  profile: personal\n")
    r = subprocess.run(["chezmoi", "--source", str(REPO), "--config", str(Path(_dir) / "c.yaml"), "--config-format", "yaml", "--destination", str(Path(_dir) / "home"),
                        "--persistent-state", str(Path(_dir) / "s.boltdb"), "--no-tty", "execute-template"],
                       input=(REPO / "dot_local/bin/executable_kgate.tmpl").read_text(), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    SCRIPT.write_text(r.stdout)
    SCRIPT.chmod(0o755)


def tearDownModule():
    shutil.rmtree(_dir, True)


class KgatePause(ComputerCase):
    def with_kgate(self, role):
        c = self.computer(role)
        (c.bin / "kgate").symlink_to(SCRIPT)
        return c

    def test_a_job_on_a_remote_computer_is_refused_and_the_command_is_not_run(self):
        c = self.with_kgate("remote")
        marker = c.tmp / "ran"
        r = c.run(["kgate", "--", "touch", str(marker)])
        self.assertEqual(r.returncode, 69, r.stdout + r.stderr)
        self.assertIn("kgate: refused:", r.stdout + r.stderr)
        self.assertIn("does not run the coordinator", r.stdout + r.stderr)
        self.assertIn("CMD was not run", r.stdout + r.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual([(x["tool"], x["rule"]) for x in c.guard_records()], [("kgate", "not-coordinator-host")], "the record names the tool that was refused")
        self.assertNotIn("kgate: kgate:", r.stdout + r.stderr, "the tool name is said once")

    def test_an_explicit_state_folder_lets_a_remote_computer_read_its_own_pause(self):
        c = self.with_kgate("remote")
        loaded = self.load(c)
        with mock.patch.dict(os.environ, c.env(COORDINATOR_STATE_DIR=str(c.tmp / "chosen")), clear=True):
            self.assertEqual(loaded.brake_dir(), str(c.tmp / "chosen" / "brake"))

    def test_a_host_reads_the_pause_in_its_state_folder(self):
        c = self.with_kgate("host")
        loaded = self.load(c)
        with mock.patch.dict(os.environ, c.env(), clear=True):
            self.assertEqual(loaded.brake_dir(), str(c.state / "brake"))
            self.assertEqual([name for name, _ in loaded.brake_reasons()], ["old"], "the pause that is in the host's folder is read")

    def test_the_subcommands_that_make_no_pod_are_not_asked_where_the_coordinator_is(self):
        c = self.with_kgate("remote")
        for argv in (["kgate", "cancel"], ["kgate", "report", "--help"], ["kgate", "prune", "--help"]):
            with self.subTest(argv):
                r = c.run(argv)
                self.assertNotIn("does not run the coordinator", r.stdout + r.stderr)
        self.assertEqual(c.guard_records(), [])

    def load(self, c):
        loader = importlib.machinery.SourceFileLoader("kgate_host_" + c.tmp.name, str(SCRIPT))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        return module


if __name__ == "__main__":
    unittest.main()
