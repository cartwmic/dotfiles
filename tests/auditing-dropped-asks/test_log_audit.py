"""log_audit.py: the audit's own log line, written only when every report passes `vouch verify`, with its numbers taken from the files.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_log_audit.py'
"""
import support  # first: keeps the run out of the real log
import datetime
import json
import tempfile
import unittest
from pathlib import Path

import test_count_register as reg

FAKE_VOUCH = '[ "$1" = verify ] || exit 2\nwhile IFS= read -r l; do case "$l" in *UNCHECKED*) exit 1;; esac; done < "$2"\n'


class LogAuditTest(unittest.TestCase):
    def audit(self, report_text, vouch=True):
        d = reg.make()
        (d / "DROPPED.md").write_text(report_text)
        (d / "WINDOW.json").write_text(json.dumps({"from": "2030-01-01T10:00:00Z", "to": "2030-01-01T12:00:00Z"}))
        path = tempfile.mkdtemp(dir=support.SCRATCH)
        if vouch:
            support.fake_executable(Path(path) / "vouch", FAKE_VOUCH)
        before = len(support.log_lines())
        r = support.run("log_audit.py", "--register", d / "REGISTER.tsv", "--join", d / "JOIN.tsv", "--window", d / "WINDOW.json", "--helpers", 12, "--rounds", 2,
                        "--started", (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"), "--report", d / "DROPPED.md", d / "ONE-PAGE.md", env={"PATH": path})
        return r, support.log_lines()[before:]

    def test_logs_one_audit_line_with_numbers_from_the_files_once_vouch_passes_every_report(self):
        r, lines = self.audit("checked report\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual((line["action"], line["outcome"]), ("log-audit", "ok"))
        self.assertEqual({k: line[k] for k in ("window_from", "owner_parts", "agent_parts", "statements", "joinable", "unlinked", "helpers", "rounds", "reports")},
                         {"window_from": "2030-01-01T10:00:00Z", "owner_parts": 3, "agent_parts": 3, "statements": 3, "joinable": 2, "unlinked": 1, "helpers": 12, "rounds": 2, "reports": 2})
        self.assertAlmostEqual(line["wall_minutes"], 90, delta=2)

    def test_a_report_that_fails_vouch_verify_or_no_vouch_at_all_logs_no_audit(self):
        r, lines = self.audit("UNCHECKED report\n")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("ok", [l["outcome"] for l in lines])
        r, lines = self.audit("checked report\n", vouch=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("ok", [l["outcome"] for l in lines])


if __name__ == "__main__":
    unittest.main()
