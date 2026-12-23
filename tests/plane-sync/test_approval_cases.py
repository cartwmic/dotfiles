"""plane_sync_gate reads schedule-approvals.yaml by the same rule as the steward reader (scheduleApproval in dot_t3/workflows/stewards.ts):
every row of tests/support/schedule_approval_cases.json, and every entry of the shipped file.

Run directly: python3 tests/plane-sync/test_approval_cases.py
"""
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import LIB  # noqa: E402

sys.path.insert(0, str(LIB))
import plane_sync_gate as gate  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
CASES = json.loads((REPO / "tests/support/schedule_approval_cases.json").read_text())["cases"]
SHIPPED = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"


class SharedCasesTest(unittest.TestCase):
    def test_the_table_is_not_empty(self):
        self.assertGreaterEqual(len(CASES), 30)

    def test_every_row_gives_the_expected_ok_and_reason(self):
        for c in CASES:
            with self.subTest(case=c["id"]):
                text = "\n".join(c["yaml"]) + "\n"
                if c["reason"] == "not-found":
                    with self.assertRaises(gate.Unreadable):
                        gate.approval(text, c["host"], c["name"])
                    continue
                self.assertEqual(gate.approval(text, c["host"], c["name"]), (c["ok"], c["reason"]))
                self.assertEqual(gate.is_enabled(text, c["host"], c["name"]), c["ok"])


class ShippedFileTest(unittest.TestCase):
    def test_every_shipped_entry_names_who_approved_it_and_when(self):
        text = SHIPPED.read_text()
        names = re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", text, re.M)
        self.assertGreaterEqual(len(names), 14)
        # every row names who approved it and when, and every row is on except agent-events (retired 2026-12-22, docs/agent-kit-frozen.md) the two x-list schedules (stopped 2026-12-23) and the two old Claude checks (docs/allowance-warning.md).
        # landing-log-copy waits for the owner's yes: it is off and names nobody.
        for name in names:
            with self.subTest(entry=name):
                entry = re.search(r"^  %s:\n((?:    .*\n|\n)*)" % re.escape(name), text, re.M).group(1)
                host = re.search(r"hosts: \[([^\],]+)", entry).group(1).strip()
                self.assertEqual(gate.approval(text, host, name), (False, "disabled") if name in ("agent-events", "landing-log-copy", "steward-x-list", "steward-x-list-audit", "steward-token-efficiency", "steward-token-burn-rate") else (True, "ok"))
                entry_lines = entry.splitlines()
                if name == "landing-log-copy":
                    self.assertEqual((gate.entry_scalar(entry_lines, "approved_by"), gate.entry_scalar(entry_lines, "approved_at")), ("", ""))
                    continue
                self.assertNotEqual(gate.entry_scalar(entry_lines, "approved_by"), "")
                self.assertRegex(gate.entry_scalar(entry_lines, "approved_at"), gate.APPROVED_AT)


if __name__ == "__main__":
    unittest.main()
