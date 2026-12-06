import os
import subprocess
import sys
import unittest
from pathlib import Path

SUPPORT = Path(__file__).resolve().parent
CODE = (
    "import sys, unittest\n"
    "sys.path.insert(0, %r)\n"
    "from old_suite import pruned\n"
    "class T(unittest.TestCase):\n"
    "    def test_kept(self): pass\n"
    "    @pruned\n"
    "    def test_pruned(self): pass\n"
    "print(unittest.defaultTestLoader.getTestCaseNames(T))\n" % str(SUPPORT)
)


class OldSuite(unittest.TestCase):
    def names(self, old):
        env = {k: v for k, v in os.environ.items() if k != "CI_OLD_SUITE"}
        if old is not None:
            env["CI_OLD_SUITE"] = old
        return subprocess.run([sys.executable, "-c", CODE], env=env, capture_output=True, text=True, check=True).stdout.strip()

    def test_a_pruned_test_is_not_collected_by_default(self):
        self.assertEqual(self.names(None), "['test_kept']")

    def test_ci_old_suite_1_collects_it_again(self):
        self.assertEqual(self.names("1"), "['test_kept', 'test_pruned']")

    def test_only_the_value_1_turns_it_on(self):
        self.assertEqual(self.names("0"), "['test_kept']")


if __name__ == "__main__":
    unittest.main()
