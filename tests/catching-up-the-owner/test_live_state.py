"""live_state.py on made-up chunk files and a fake `gh`: each named pull request read once, within a cap.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_live_state.py'
"""
import support  # first: keeps the run out of the real logs
import re
import unittest

CHUNK = """# lead stream, chunk 1

## line 5 at 2030-01-01T10:00:00Z

Merged https://github.com/acme/tools/pull/1 and opened acme/tools#2, then tools#3 is waiting.
The first one again: https://github.com/acme/tools/pull/1. A fourth, https://github.com/acme/other/pull/9, is missing.
A path such as docs/readme#2 is not a pull request, and tools#3 repeats.
"""
FAKE_GH = '''echo "$3" >> "$(dirname "$0")/calls"
case "$3" in
  */pull/1) echo '{"state":"MERGED","headRefOid":"aaa111","mergedAt":"2030-01-01T09:00:00Z"}' ;;
  */pull/9) echo "could not resolve to a pull request" >&2; exit 1 ;;
  *) echo '{"state":"OPEN","headRefOid":"ccc333","mergedAt":null}' ;;
esac
'''


class LiveStateTest(unittest.TestCase):
    def setUp(self):
        self.work = support.scratch_dir()
        (self.work / "chunks").mkdir()
        (self.work / "chunks" / "lead-001.md").write_text(CHUNK)
        self.gh = support.fake_executable(self.work / "fake-gh", FAKE_GH)

    def run_it(self, *extra):
        r = support.run("live_state.py", self.work / "chunks", "--out", self.work / "live.tsv", "--gh", self.gh, "--default-owner", "acme", *extra)
        rows = [l.split("\t") for l in (self.work / "live.tsv").read_text().splitlines()] if (self.work / "live.tsv").exists() else []
        calls = (self.work / "calls").read_text().splitlines() if (self.work / "calls").exists() else []
        return r, rows, calls

    def test_each_pull_request_is_read_once_with_its_state_head_merge_time_and_read_time(self):
        r, rows, calls = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rows[0], ["repo", "number", "state", "head", "merged_at", "read_at", "note"])
        self.assertEqual([tuple(x[:5]) for x in rows[1:]], [
            ("acme/tools", "1", "MERGED", "aaa111", "2030-01-01T09:00:00Z"),
            ("acme/tools", "2", "OPEN", "ccc333", ""),
            ("acme/tools", "3", "OPEN", "ccc333", ""),
            ("acme/other", "9", "", "", ""),
        ])
        self.assertTrue(all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", x[5]) for x in rows[1:]))
        self.assertTrue(rows[4][6].startswith("unreadable: could not resolve"))
        self.assertEqual(len(calls), 4)
        self.assertIn("read 3, not read 0, unreadable 1", r.stdout)

    def test_the_cap_stops_the_calls_and_marks_the_rest_not_read(self):
        r, rows, calls = self.run_it("--max-calls", "2")
        self.assertEqual(len(calls), 2)
        self.assertEqual([x[6][:8] for x in rows[3:]], ["not read", "not read"])
        self.assertEqual([x[2] for x in rows[3:]], ["", ""])
        self.assertIn("read 2, not read 2", r.stdout)


if __name__ == "__main__":
    unittest.main()
