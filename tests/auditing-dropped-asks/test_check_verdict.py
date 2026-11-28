"""check_verdict.py: a reader's verdict becomes an exit code only for the exact bytes read, from a reader who did not write them.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_check_verdict.py'
"""
import support  # first: keeps the run out of the real log
import hashlib
import tempfile
import unittest
from pathlib import Path


class CheckVerdictTest(unittest.TestCase):
    def verdict(self, report_bytes=b"the report\n", check="recall", sha=None, reader="reader-1", verdict="PASS", writer="writer-0", ask="recall"):
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        (d / "REPORT.md").write_bytes(b"the report\n")
        digest = sha or hashlib.sha256(report_bytes).hexdigest()
        (d / "V.md").write_text(f"check: {check}\nfile-sha256: {digest}\nreader: {reader}\nverdict: {verdict}\n\nreason\n")
        extra = ["--writer", writer] if writer else []
        return support.run("check_verdict.py", ask, d / "REPORT.md", d / "V.md", *extra)

    def test_pass_only_for_this_check_these_bytes_a_named_other_reader_and_a_pass(self):
        self.assertEqual(self.verdict().returncode, 0)
        cases = [
            ("another check", dict(check="facts"), "is for check 'facts'"),
            ("other bytes", dict(report_bytes=b"the report, edited\n"), "read other bytes"),
            ("the writer read it", dict(reader="Writer-1", writer="writer-1"), "is the file's writer"),
            ("the reader said FAIL", dict(verdict="FAIL"), "verdict is 'FAIL'"),
            ("no reader named", dict(reader=" "), "names no reader"),
        ]
        self.assertEqual(self.verdict(writer="").returncode, 2)
        for name, kwargs, why in cases:
            with self.subTest(name):
                r = self.verdict(**kwargs)
                self.assertEqual(r.returncode, 1)
                self.assertIn(why, r.stdout)

    def test_a_missing_verdict_file_and_an_unknown_check_exit_2(self):
        self.assertEqual(support.run("check_verdict.py", "recall", "/no/report", "/no/verdict", "--writer", "w").returncode, 2)
        self.assertEqual(support.run("check_verdict.py", "taste", "a", "b", "--writer", "w").returncode, 2)


if __name__ == "__main__":
    unittest.main()
