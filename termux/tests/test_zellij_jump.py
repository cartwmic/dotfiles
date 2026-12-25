"""Phone pane links must carry a decimal pane number."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class Jump(unittest.TestCase):
    def test_only_decimal_panes_reach_ssh(self):
        script = Path(__file__).resolve().parents[2] / "bin/executable_zellij-jump"
        with tempfile.TemporaryDirectory() as tmp:
            ssh = Path(tmp) / "ssh"
            ssh.write_text('#!/bin/sh\necho contacted\n')
            ssh.chmod(0o755)
            for pane in ("42", "0", "", "1'", "1;", "-1", "1 2", "3\n"):
                with self.subTest(pane=pane):
                    result = subprocess.run(["bash", script, pane], capture_output=True, text=True,
                                            env={**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"]})
                    self.assertEqual(result.stdout, "contacted\n" if pane.isdecimal() else "")
