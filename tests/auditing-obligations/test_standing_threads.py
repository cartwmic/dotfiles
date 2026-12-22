"""standing.py: which threads the daily check reads, through its real query on a made-up T3 store. The rule on plain values is in test_thread_seats.py.

Run: python3 tests/auditing-obligations/test_standing_threads.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import datetime
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(support.SCRIPTS))
import standing  # noqa: E402
import test_standing as world  # noqa: E402  (its store and clock; imported whole, so its tests do not run again here)
import thread_seats  # noqa: E402


class ThreadsRead(unittest.TestCase):
    def setUp(self):
        self.w = world.World()

    AGENT = {"createdBy": "agent"}
    DEFAULT_INSTANCES = ("claudeAgent", "codex", "antigravity", "cursor", "pi")

    def started(self, tid, instance, brief, payload=None, title="A thread", brief_payload=None):
        """A thread started ten days before the window, whose first message is `brief`, with one message inside the window of run 0 that quotes another seat's line."""
        self.w.thread(tid, title, instance, json.dumps(self.AGENT if payload is None else payload))
        self.w.msg(world.iso(world.N0 - 10 * world.DAY), tid, brief, by="agent", payload=brief_payload)
        self.w.msg(world.iso(self.w.window(0)[0] + datetime.timedelta(hours=1)), tid, "Seat: builder\nThis is what the builder was told")

    def threads_read(self):
        self.w.chat(0)   # t-lead always has a message, so a run always has a folder
        return {r["thread_id"] for r in world.tsv_rows(Path(self.w.inputs(0)["out"]) / "THREADS.tsv")} - {"t-lead"}

    def test_a_lead_on_every_default_instance_is_read(self):
        for instance in self.DEFAULT_INSTANCES:
            self.started(f"t-{instance}", instance, "Seat: Lead · model some-model high\n\nGoal: the export.")
        self.assertEqual(self.threads_read(), {f"t-{i}" for i in self.DEFAULT_INSTANCES})

    def test_an_agent_started_thread_that_names_no_seat_is_read_on_every_default_instance(self):
        for instance in self.DEFAULT_INSTANCES:
            self.started(f"t-{instance}", instance, "Please own the export. Ask the reviewer seat for a review.")
        self.assertEqual(self.threads_read(), {f"t-{i}" for i in self.DEFAULT_INSTANCES})

    def test_a_thread_on_the_old_lead_instance_is_read_whatever_its_first_message_says(self):
        self.started("t-old", "seat-lead", "Seat: scout, a model", payload={})
        self.assertEqual(self.threads_read(), {"t-old"})

    def test_a_thread_that_is_not_a_lead_is_not_read(self):
        for n, brief in enumerate(("Seat: Builder · model x", "Seat: Reviewer astra, a model", "Seat: planner. Model: x", "**Seat:** scout", "Seat: computer use (x)", "Read your brief first.\n\nSeat: builder")):
            self.started(f"t-seat-{n}", "claudeAgent", brief)
        for instance in ("seat-builder", "seat-reviewer", "seat-planner", "seat-computer", "seat-scout", "claude-judge", "seat-homelab-chat"):
            self.started(f"t-kept-{instance}", instance, "Please do the export")
        lead = "Seat: Lead, a model"
        self.started("t-chat", "seat-homelab-chat", lead)
        self.started("t-helper", "codex", lead, payload={**self.AGENT, "lineage": {"relationshipToParent": "subagent"}})
        self.started("t-delegated", "codex", lead, payload={**self.AGENT, "delegatedFrom": {"threadId": "t-lead"}})
        self.started("workflow:1", "claudeAgent", lead)
        self.started("t-steward", "claudeAgent", lead, title="steward-daily")
        self.started("t-scheduled", "claudeAgent", "Run the weekly check", brief_payload={"scheduledTaskId": "scheduled-task:1"})
        self.assertEqual(self.threads_read(), set())

    def store(self):
        db = standing.open_store(self.w.t3)
        self.addCleanup(db.close)
        return db

    def test_a_stored_thread_is_known_by_its_first_user_message(self):
        lead = "Seat: Lead, a model"
        self.w.thread("t-two", "Export", "claudeAgent", json.dumps(self.AGENT))
        self.w.msg(world.iso(world.N0 - 8 * world.DAY), "t-two", "Seat: Reviewer, a model", by="agent")   # stored first, sent last
        self.w.msg(world.iso(world.N0 - 9 * world.DAY), "t-two", lead, by="agent")
        self.w.msg(world.iso(world.N0 - 10 * world.DAY), "t-two", "Seat: Builder, a model", by="agent", role="assistant")
        self.w.thread("t-silent", "Export", "codex", json.dumps(self.AGENT))
        seats = thread_seats.Seats(self.store())
        self.assertEqual(seats.thread("t-two"), thread_seats.Thread("claudeAgent", True, True, False, lead))
        self.assertEqual(seats.thread("t-two").brief, lead)
        self.assertEqual(seats.thread("t-silent"), thread_seats.Thread("codex", True, True, False, ""))
        self.assertEqual(seats.thread("t-unknown"), thread_seats.UNKNOWN)
        self.assertEqual((seats.is_lead("t-unknown"), seats.seat_of("t-unknown")), (False, ""))

    def test_the_threads_of_a_window_are_main_and_the_leads_with_a_message_in_it(self):
        self.started("t-export", "codex", "Seat: Lead, a model", title="Export")
        self.started("t-builder", "codex", "Seat: Builder, a model")
        self.started("t-main", "claudeAgent", "hello", payload={"createdBy": "user"}, title="Main")
        start, end = map(world.iso, self.w.window(0))
        db = self.store()
        self.assertEqual(standing.threads_in(db, start, end), [("t-export", "Export", "codex", 1), ("t-main", "Main", "claudeAgent", 1)])
        for k in (-1, 1):   # the day before and the day after hold no message
            with self.subTest(window=k):
                self.assertEqual(standing.threads_in(db, *map(world.iso, self.w.window(k))), [])


if __name__ == "__main__":
    unittest.main()
