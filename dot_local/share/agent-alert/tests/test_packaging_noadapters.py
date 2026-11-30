"""The worked source example on a copy of the deployed tree whose adapters/ directory was deleted.

Run (from the repository root):

    python3 -m unittest discover -s dot_local/share/agent-alert/tests -p 'test_packaging_noadapters.py'

This is the layering check of test_packaging.py that is about a tree without adapters/. It used to run the whole of test_core.py a
second time too, but that run never used this copy: it called `common.deployed_copy()`, which builds a tree of its own with the
adapters already deleted, so it was the same 30 tests as test_core.py. test_core.py now says so itself
(DeployedLayoutTests.test_copy_has_no_adapters_and_core_names_no_adapter), and every other test in it runs against that tree.
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402


class NoAdaptersTests(unittest.TestCase):
    def test_the_worked_source_example_runs_on_a_copy_without_adapters(self):
        copy = Path(tempfile.mkdtemp(prefix="agent-alert-noadapters-"))
        self.addCleanup(shutil.rmtree, copy, ignore_errors=True)
        shutil.copytree(common.deployed_copy(delete_adapters=False), copy / "tree", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        tree = copy / "tree"
        shutil.rmtree(tree / "adapters")
        self.assertTrue((tree / "core" / "agent-alert").is_file())
        self.assertTrue((tree / "examples" / "source-example.py").is_file())
        self.assertFalse((tree / "adapters").exists())
        # the copy runs the worked source example: an event goes in and comes out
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
