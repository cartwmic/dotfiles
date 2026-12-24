"""The real T3 installer and a real release, run by install_t3.sh --container in a throwaway home. By hand, not part of the suite: it downloads the release three times.

    python3 tests/t3-pin/real_installer.py 0.1.18-nightly.20261221.6587
"""
import os
import shutil
import sys

from test_install_t3_container import Machine


class Real(Machine):
    def runTest(self):
        self.note(VERSION)
        self.chats()
        for state in ("cleared volume", "folder cut short, an unquoted command that still runs an older version", "libraries gone"):
            program = self.versions / VERSION / "t3"
            if state == "libraries gone":
                shutil.rmtree(program.parent / "node_modules")
            elif program.exists():
                self.good_folder("0.1.9")
                self.unquoted("0.1.9")
                program.write_bytes(program.read_bytes()[:4096])
            done = self.start(T3_INSTALL_URL="https://t3.codes/install.sh")
            self.assertEqual((done.returncode, self.version()), (0, f"t3 v{VERSION}"), done.stdout + done.stderr)
            self.assertEqual(self.command.read_text(), f"#!/bin/sh\nexec '{program}' \"$@\"\n")
            self.assertTrue((program.parent / "node_modules").is_dir())
            print(f"== {state}, {os.uname().machine}\n{done.stdout}{done.stderr}{self.command}:\n{self.command.read_text()}t3 --version: {self.version()}")


VERSION = sys.argv[1]
result = Real().run()
for _, trace in result.errors + result.failures:
    print(trace, file=sys.stderr)
sys.exit(not result.wasSuccessful())
