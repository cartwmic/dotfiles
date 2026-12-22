"""thread_seats.py: the rule for which threads are leads, and the seat a thread's work is reported under. Pure functions and plain values: no database.
The daily check's own query is in test_standing_threads.py.

Run: python3 tests/auditing-obligations/test_thread_seats.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import sys
import unittest

sys.path.insert(0, str(support.SCRIPTS))
import standing  # noqa: E402
from thread_seats import Thread, as_thread, is_lead, named_seat, seat_of  # noqa: E402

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

    def test_only_a_lead_is_reported_as_one_whatever_its_first_message_says(self):
        for name, value in (("a helper", thread("codex", LEAD, top_level=False)), ("an automatic run", thread("antigravity", LEAD, by_agent=False)), ("a scheduled job", thread("claudeAgent", LEAD, scheduled=True))):
            with self.subTest(name):
                self.assertEqual((seat_of(value), is_lead(value)), ("", False))
        self.assertEqual(seat_of(thread("codex", LEAD, top_level=False), "seat-lead"), "lead")   # the old lead instance says it by itself
        self.assertEqual(seat_of(thread("codex", "Seat: Builder, x", top_level=False)), "builder")

    def test_the_seat_a_brief_names(self):
        for brief, seat in (("Seat: lead. Model: x", "lead"), ("Seat: lead — Model: x", "lead"), ("Seat: Lead (model: x)", "lead"), ("Seat: Fast-Ship Lead (model: x)", "lead"), ("**Seat:** Lead\nBar: y", "lead"),
                            ("Read your brief.\n\nSeat: Lead, x", "lead"), ("Seat: Builder · model x", "builder"), ("Seat: builder - the lead is t-1", "builder"), ("Seat: Builder under the lead", "builder"), ("Seat: Reviewer astra, x", "reviewer"),
                            ("Seat: review", "reviewer"), ("Seat: Planner — x", "planner"), ("Seat: Coordinator — x", "coordinator"), ("Seat: helper to the export lead", "helper"), ("Seat: Computer use, x", "computer use"),
                            ("> Seat: Builder, x", ""), ("> Seat: Builder, x\nSeat: Lead, x", "lead"), ("", ""), ("Lead, x (seat-lead). Brief from the owner", ""), ("The seat: builder is not named here", ""), ("One\nTwo\nThree\nSeat: builder", "")):
            with self.subTest(brief=brief):
                self.assertEqual(named_seat(brief), seat)

    def test_a_session_keeps_the_seat_of_the_instance_it_ran_on(self):
        moved = thread("claudeAgent", LEAD)
        self.assertEqual([seat_of(moved, i) for i in ("seat-builder", "codex", None)], ["builder", "lead", "lead"])


class DailyCheck(unittest.TestCase):
    def test_main_and_the_coordinator_are_read_and_the_owners_other_chats_are_not(self):
        for title, value, want in (("Main", thread("claudeAgent", "hello", by_agent=False), True), ("Work", thread("coordinator", NO_SEAT), True), ("Work", thread("claudeAgent", "Seat: Coordinator, x"), True),
                                   ("A chat", thread("claudeAgent", "hello", by_agent=False), False)):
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
