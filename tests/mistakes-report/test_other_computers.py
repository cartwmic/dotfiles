"""The other linked computers on the weekly page: a small table for each, and no removal proposal that they speak against (other_computers.py). The counts are what steward-checks/count_days.py prints; all are made up.

Run: python3 tests/mistakes-report/test_other_computers.py
"""
import html as htmllib
import re
import tempfile
import unittest

import test_process_week as world

mr, pw = world.mr, world.pw
QUIET, WRONG, PUBLIC = "quiet", "wrong", pw.PUBLIC


def counts(**changes):
    logs = {name: {"rows": 9, "last": "2026-11-15T07:00", "skipped": 0} for name in ("refused actions", "small-model checks", "scheduled runs", "landings", "public-text checks")}
    return {"days": 7, "from": "2026-11-08T08:00", "to": "2026-11-15T08:00", "logs": logs, "missing": [], "failed": {}, "refused": {"merge": 2, "stash": 1}, "small_models": {"claims": {"calls": 9, "refused": 1, "usd": 0.02}},
            "scheduled": {"job-a": {"healthy": 6, "turn-failed": 1}, "job-b": {"healthy": 1}}, "landed": 5, "landings_refused": 3, "t3_runs": {"lead": {"completed": 100, "failed": 70}, "pi": {"failed": 1, "completed": 2}}, "failed_tool_calls": 4, **changes}


def computer(name="agent-host", **changes):
    return {"name": name, "counts": counts(**changes)}


def words(html):
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", html)).split())


class Tables(unittest.TestCase):
    def test_each_computer_has_its_numbers(self):
        page = words(mr.other_computers.render([computer(), computer("two", refused={}, small_models={}, scheduled={}, landed=0, landings_refused=0, t3_runs={}, failed_tool_calls=0)]))
        first, second = page.split(" two ")
        for said in ("agent-host", "from 2026-11-08T08:00 to 2026-11-15T08:00 (UTC)", "T3 runs 173, of which 71 failed", "Refused actions 3: merge 2, stash 1", "Small-model checks 9 calls, 1 refused, $0.02",
                     "Scheduled runs healthy 7, turn-failed 1", "Landings 5 landed, 3 refused", "Failed tool calls 4"):
            self.assertIn(said, first)
        for said in ("T3 runs 0", "Refused actions 0", "Small-model checks 0 calls, 0 refused, $0.00", "Scheduled runs 0", "Landings 0 landed, 0 refused", "Failed tool calls 0"):
            self.assertIn(said, second)

    def test_a_number_that_was_not_counted_is_never_a_zero(self):
        gone = dict(refused={}, small_models={}, landed=0, landings_refused=0, t3_runs={}, failed_tool_calls=0)
        page = words(mr.other_computers.render([computer(**gone, missing=["refused actions", "small-model checks", "public-text checks", "landings", "Claude session files"], failed={"T3 runs": "DatabaseError"})]))
        for said in ("T3 runs could not be read (DatabaseError)", "Refused actions no such log there", "Small-model checks no such log there", "Refused public texts no such log there", "Landings no such log there", "Failed tool calls no such log there"):
            self.assertIn(said, page)
        half = counts()["logs"]
        half["landings"] = {"rows": 8, "last": "", "skipped": 2}
        self.assertIn("5 landed, 3 refused (2 rows could not be read)", words(mr.other_computers.render([computer(logs=half)])))

    def test_a_computer_that_was_not_read_has_the_reason_and_no_table(self):
        html = mr.other_computers.render([{"name": "agent-host", "notRead": "it is <off>"}])
        self.assertIn("agent-host Not read: it is <off>.", words(html))
        self.assertNotIn("<table", html)

    def test_no_other_computer_is_no_section(self):
        self.assertEqual(mr.other_computers.render([]), "")


class Proposals(unittest.TestCase):
    """`evidence()` proposes three checks when this computer is the only one."""

    def section(self, others):
        with tempfile.TemporaryDirectory() as root:
            world.write_logs(root, world.evidence(), world.at(0, -10))
            wins = mr.windows(world.NOW)
            html, record = mr.process_section(pw.machines(root, env={"STEWARD_HOSTNAME": "omarchy"}), world.REVIEW, wins, world.NOW, others)
        self.assertNotIn("process_error", record)
        return words(html), record["removal_proposals"]

    def test_a_check_is_proposed_only_when_no_other_computer_speaks_against_it(self):
        everything = self.section([])[1]
        self.assertEqual(sorted(everything), sorted([QUIET, WRONG, PUBLIC]))
        self.assertEqual(self.section([computer()])[1], everything, "read, and none of the three stopped something there")
        self.assertEqual(self.section([computer(missing=["refused actions", "small-model checks", "public-text checks"], logs={})])[1], everything, "a log that does not exist there says nothing against it")
        page, left = self.section([computer(), computer("two", refused={QUIET: 1})])
        self.assertEqual(sorted(left), sorted([WRONG, PUBLIC]))
        self.assertIn("quiet: it stopped something on two", page)
        self.assertEqual(sorted(self.section([computer(small_models={WRONG: {"calls": 3, "refused": 1, "usd": 0}})])[1]), sorted([QUIET, PUBLIC]))
        self.assertEqual(sorted(self.section([computer(refused={PUBLIC: 2})])[1]), sorted([QUIET, WRONG]))

    def test_nothing_is_proposed_while_a_computer_or_its_refusals_were_not_read(self):
        half = counts()["logs"]
        half["refused actions"] = {"rows": 8, "last": "", "skipped": 1}
        for other, why in (({"name": "two", "notRead": "it is off"}, "two was not read"), (computer("two", failed={"small-model checks": "PermissionError"}), "the small-model checks of two could not be read in full"),
                           (computer("two", logs=half), "the refused actions of two could not be read in full")):
            page, left = self.section([computer(), other])
            self.assertEqual(left, [])
            self.assertIn("None this week.", page)
            self.assertIn("%s: %s" % (QUIET, why), page)
        self.assertEqual(len(self.section([computer(failed={"T3 runs": "DatabaseError"})])[1]), 3, "a log that holds no refusals does not matter here")


if __name__ == "__main__":
    unittest.main()
