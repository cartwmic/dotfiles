"""The static @real_path count (ledger.count_real_path): an AST scan of source text, never a count of run rows.

    python3 -m unittest discover -s tests/test-ledger -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/test-ledger"))
import ledger  # noqa: E402

SOURCE = '''
from tests.support.real_path import real_path


class T:
    @real_path
    def test_a(self):
        pass

    @real_path()
    def test_b(self):
        pass

    def test_c(self):
        pass

    @other_decorator
    def test_d(self):
        pass
'''


class CountRealPath(unittest.TestCase):
    def test_counts_bare_and_called_forms(self):
        self.assertEqual(ledger.count_real_path(SOURCE), 2)

    def test_no_marks_counts_zero(self):
        self.assertEqual(ledger.count_real_path("def test_x():\n    pass\n"), 0)

    def test_marker_module_sets_the_attribute_the_hook_reads(self):
        sys.path.insert(0, str(ROOT))
        from tests.support.real_path import real_path

        @real_path
        def marked(self):
            pass

        @real_path()
        def called(self):
            pass

        self.assertTrue(marked._noskip_real_path)
        self.assertTrue(called._noskip_real_path)


if __name__ == "__main__":
    unittest.main()
