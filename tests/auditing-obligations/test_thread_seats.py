"""thread_seats.py: the rule for which threads are leads, and the seat a thread's work is reported under. Pure functions and plain values: no database.
The daily check's own query is in test_standing.py.

Run: python3 tests/auditing-obligations/test_thread_seats.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import sys
import unittest

sys.path.insert(0, str(support.SCRIPTS))
import standing  # noqa: E402
from thread_seats import Thread, as_thread, is_lead, seat_of  # noqa: E402

LEAD, NO_SEAT = "Seat: Lead · model x\nOwn the export.", "Own the export and report back."
AGENT = {"createdBy": "agent"}


def thread(instance, brief, by_agent=True, top_level=True, scheduled=False):
    return Thread(instance, by_agent, top_level, scheduled, brief)


class Rule(unittest.TestCase):
    def test_the_seat_work_is_reported_under(self):
        cases = [(f"a lead on {i}", thread(i, LEAD), "lead") for i in ("claudeAgent", "codex", "antigravity", "cursor", "pi")] + [
            ("the old lead instance", thread("seat-lead", "Seat: scout", by_agent=False), "lead"),
            ("no seat named", thread("claudeAgent", NO_SEAT), "lead"),
            ("the old builder instance", thread("seat-builder", NO_SEAT), "builder"),
            ("a builder", thread("claudeAgent", "Seat: Builder, x"), "builder"),
            ("a reviewer", thread("codex", "Seat: Reviewer astra, x"), "reviewer"),
            ("a planner", thread("claudeAgent", "Seat: planner. Model: x"), "planner"),
            ("a helper", thread("claudeAgent", NO_SEAT, top_level=False), ""),
            ("a scheduled job", thread("claudeAgent", NO_SEAT, scheduled=True), ""),
            ("the owner's own chat", thread("claudeAgent", NO_SEAT, by_agent=False), ""),
            ("a seat with no report of its own", thread("claudeAgent", "Seat: scout"), "")]
        for name, value, want in cases:
            with self.subTest(name):
                self.assertEqual(seat_of(value), want)

    def test_a_helper_told_it_is_a_lead_is_reported_as_one_but_is_not_a_lead(self):
        helper = thread("codex", LEAD, top_level=False)
        self.assertEqual((seat_of(helper), is_lead(helper)), ("lead", False))

    def test_a_session_keeps_the_seat_of_the_instance_it_ran_on(self):
        moved = thread("claudeAgent", LEAD)
        self.assertEqual([seat_of(moved, i) for i in ("seat-builder", "codex", None)], ["builder", "lead", "lead"])


class DailyCheck(unittest.TestCase):
    def test_main_the_coordinator_and_leads_are_read(self):
        for title, value, want in (("Main", thread("claudeAgent", "hello", by_agent=False), True), ("Export", thread("codex", LEAD), True), ("Work", thread("coordinator", NO_SEAT), True), ("Work", thread("claudeAgent", "Seat: Coordinator, x"), True),
                                   ("Export", thread("claudeAgent", "Seat: Builder, x"), False), ("Export", thread("codex", LEAD, top_level=False), False), ("A chat", thread("claudeAgent", "hello", by_agent=False), False)):
            with self.subTest(title=title, thread=value):
                self.assertEqual(standing.is_read(title, value), want)


class StoredThread(unittest.TestCase):
    def test_a_thread_an_agent_started(self):
        self.assertEqual(as_thread("codex", AGENT, {"text": LEAD}), thread("codex", LEAD))

    def test_a_helper_is_not_top_level(self):
        for payload in ({"lineage": {"relationshipToParent": "subagent"}}, {"delegatedFrom": {"threadId": "t-lead"}}):
            with self.subTest(payload=payload):
                self.assertFalse(as_thread("codex", {**AGENT, **payload}, {"text": LEAD}).top_level)
        self.assertTrue(as_thread("codex", {**AGENT, "lineage": {"relationshipToParent": None}}, {"text": LEAD}).top_level)

    def test_a_schedule_started_it(self):
        self.assertTrue(as_thread("codex", AGENT, {"text": NO_SEAT, "scheduledTaskId": "scheduled-task:1"}).scheduled)

    def test_only_the_first_message_names_the_seat(self):
        self.assertEqual(seat_of(as_thread("codex", {**AGENT, "title": "Seat: reviewer", "text": "Seat: reviewer"}, {"text": "Seat: builder"})), "builder")
        self.assertEqual(as_thread("codex", AGENT, {}).brief, "")

    def test_the_instance_comes_from_the_row_then_the_payload(self):
        self.assertEqual([as_thread(i, {"providerInstanceId": "pi"}, {}).instance for i in ("codex", None)], ["codex", "pi"])
        self.assertEqual(as_thread(None, {}, {}).instance, "")


if __name__ == "__main__":
    unittest.main()
