"""The two op shim files share some code by copy, because the service-account file must stay plain shell (no include).

    python3 -m unittest discover -s tests/pi-op-shim -p 'test_op_shim_shared_blocks.py' -v

Each shared block sits between `# BEGIN shared block: NAME` and `# END shared block: NAME`. The blocks must be byte for byte the
same in both files, so one cannot drift from the other again (the service-account copy once lacked the skip of a shim copy).
"""
import re
import unittest

from connect_support import SA_SHIM, SHIM

BLOCK = re.compile(r"^# BEGIN shared block: (\S+)\n(.*?)^# END shared block: \1\n", re.S | re.M)
EXPECTED = {"log-refusal", "re-entry-guard"}


def blocks(path):
    found = {}
    for name, body in BLOCK.findall(path.read_text()):
        assert name not in found, "%s: block %s appears twice" % (path.name, name)
        found[name] = body
    return found


class SharedBlocks(unittest.TestCase):
    def test_both_files_hold_the_same_named_blocks(self):
        self.assertEqual(set(blocks(SHIM)), EXPECTED)
        self.assertEqual(set(blocks(SA_SHIM)), EXPECTED)

    def test_each_block_is_byte_for_byte_the_same_in_both_files(self):
        connect, service = blocks(SHIM), blocks(SA_SHIM)
        for name in sorted(EXPECTED):
            with self.subTest(block=name):
                self.assertEqual(connect[name], service[name])

    def test_every_begin_has_an_end(self):
        for path in (SHIM, SA_SHIM):
            text = path.read_text()
            self.assertEqual(text.count("# BEGIN shared block:"), text.count("# END shared block:"), path.name)
            self.assertEqual(text.count("# BEGIN shared block:"), len(EXPECTED), path.name)


if __name__ == "__main__":
    unittest.main()
