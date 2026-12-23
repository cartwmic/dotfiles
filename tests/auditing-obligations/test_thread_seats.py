"""thread_seats.py: the seat a thread's first message names, on plain text. What a thread may use because of it is in tests/caller-limits.

Run: python3 tests/auditing-obligations/test_thread_seats.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import sys
import unittest

sys.path.insert(0, str(support.SCRIPTS))
from thread_seats import named_seat  # noqa: E402


class Rule(unittest.TestCase):
    def test_the_seat_a_brief_names(self):
        for brief, seat in (("Seat: lead. Model: x", "lead"), ("Seat: lead — Model: x", "lead"), ("Seat: Lead (model: x)", "lead"), ("Seat: Fast-Ship Lead (model: x)", "lead"), ("**Seat:** Lead\nBar: y", "lead"),
                            ("Read your brief.\n\nSeat: Lead, x", "lead"), ("Seat: Builder · model x", "builder"), ("Seat: builder - the lead is t-1", "builder"), ("Seat: Builder under the lead", "builder"), ("Seat: Reviewer astra, x", "reviewer"),
                            ("Seat: review", "reviewer"), ("Seat: Planner — x", "planner"), ("Seat: Coordinator — x", "coordinator"), ("Seat: helper to the export lead", "helper"), ("Seat: Computer use, x", "computer use"),
                            ("> Seat: Builder, x", ""), ("> Seat: Builder, x\nSeat: Lead, x", "lead"), ("", ""), ("Lead, x (seat-lead). Brief from the owner", ""), ("The seat: builder is not named here", ""), ("One\nTwo\nThree\nSeat: builder", "")):
            with self.subTest(brief=brief):
                self.assertEqual(named_seat(brief), seat)


if __name__ == "__main__":
    unittest.main()
