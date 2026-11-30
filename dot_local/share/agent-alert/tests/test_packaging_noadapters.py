"""The core tests and the worked source example on a copy of the deployed tree whose adapters/ directory was deleted.

Run (from the repository root):

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
        -s dot_local/share/agent-alert/tests -p 'test_packaging_noadapters.py'

This is the layering check of test_packaging.py that runs the whole of test_core.py a second time, so it takes as long as that file.
It lives in its own file so the CI runner (scripts/ci-linux.sh) can run it beside test_packaging.py, not after it, and the folder's
wall time is the longest file's, not their sum.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

TOOL = common.TOOL_SOURCE_DIR


class NoAdaptersTests(unittest.TestCase):
    def test_core_tests_and_the_worked_source_example_pass_on_a_copy_without_adapters(self):
        copy = Path(tempfile.mkdtemp(prefix="agent-alert-noadapters-"))
        self.addCleanup(shutil.rmtree, copy, ignore_errors=True)
        shutil.copytree(common.deployed_copy(delete_adapters=False), copy / "tree", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        tree = copy / "tree"
        shutil.rmtree(tree / "adapters")
        self.assertTrue((tree / "core" / "agent-alert").is_file())
        self.assertTrue((tree / "examples" / "source-example.py").is_file())
        self.assertFalse((tree / "adapters").exists())
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(TOOL / "tests"), "-p", "test_core.py"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=environment,
            timeout=600,
            text=True,
            encoding="utf-8",
        )
        summary = result.stdout.strip().splitlines()[-3:]
        print("core tests on a deployed copy without adapters/:", " | ".join(summary))
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])
        self.assertIn("OK", summary[-1])
        # and the copy really runs the worked source example: an event goes in and comes out
        scratch = common.Scratch(cli=tree / "core" / "agent-alert")
        self.addCleanup(scratch.cleanup)
        example = subprocess.run(
            [sys.executable, str(tree / "examples" / "source-example.py")],
            input="standalone-pane idle\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=scratch.env(),
            timeout=60,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual((example.returncode, example.stderr), (0, ""))
        self.assertEqual([(e["worker"], e["kind"]) for e in scratch.events()], [("standalone-pane", "finished")])
        self.assertIn('"worker":"standalone-pane"', scratch.run("tail", "--since", "0").stdout)


if __name__ == "__main__":
    unittest.main()
