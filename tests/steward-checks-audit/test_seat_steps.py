"""What each audit-1116 script does with a thread's seat after the shared rule has named it. Pure functions and plain values: no database, no files.

Run: python3 tests/steward-checks-audit/test_seat_steps.py
"""
import os
import sys
import unittest
from pathlib import Path

AUDIT = Path(__file__).resolve().parents[2] / "dot_local" / "share" / "steward-checks" / "audit-1116"
os.environ.pop("AUDIT_COMPLETE_FROM", None)
sys.dont_write_bytecode = True
sys.path[:0] = [str(AUDIT / piece) for piece in ("A-spend-map", "B-rework", "C-time", "D-instructions")]
import instruction_load  # noqa: E402
import rework_analysis  # noqa: E402
import rework_common  # noqa: E402
import spend_map  # noqa: E402
import time_map  # noqa: E402
import thread_seats  # noqa: E402  (the scripts put its folder on the path)

START, END = "2026-12-01T00:00:00", "2026-12-08T00:00:00"


def thread(instance, brief):
    return thread_seats.Thread(instance, True, True, False, brief)


class FailedBuilderRuns(unittest.TestCase):
    BUILDERS = {"b-new": thread("claudeAgent", "Seat: Builder, x"), "b-old": thread("seat-builder", "Do the export")}
    REVIEWER = {"r-old": thread("seat-reviewer", "Check the export")}

    def count(self, threads, runs):
        return dict(rework_analysis.builder_runs_not_completed({tid: {"instance": t.instance} for tid, t in threads.items()}, runs,
                                                               lambda tid, instance: thread_seats.seat_of(threads[tid], instance), START, END))

    def test_only_builders_failed_runs_count_whichever_thread_comes_last(self):
        for last, threads in (("a thread on the reviewer instance", {**self.BUILDERS, **self.REVIEWER}), ("a thread on the builder instance", {**self.REVIEWER, **self.BUILDERS})):
            with self.subTest(last=last):
                runs = {tid: [("2026-12-03T10:00:00.000Z", None, "failed", t.instance)] for tid, t in threads.items()}
                self.assertEqual(self.count(threads, runs), {("full", "failed"): 2, ("complete", "failed"): 2})

    def test_only_runs_that_did_not_complete_inside_the_window_count(self):
        runs = {"b-new": [("2026-12-03T10:00:00.000Z", None, status, "claudeAgent") for status in ("completed", "cancelled", "interrupted", "running")]
                + [("2026-11-30T23:00:00.000Z", None, "failed", "claudeAgent"), ("2026-12-08T00:00:01.000Z", None, "failed", "claudeAgent"), (None, None, "failed", "claudeAgent")]}
        self.assertEqual(self.count(self.BUILDERS, runs), {("full", "cancelled"): 1, ("complete", "cancelled"): 1, ("full", "interrupted"): 1, ("complete", "interrupted"): 1})


class Labels(unittest.TestCase):
    def test_spend_map_puts_a_helper_under_the_nearest_lead_above_it(self):
        threads = {tid: {"title": title, "instance": instance, "parent": parent} for tid, title, instance, parent in (
            ("top", "Top lead", "claudeAgent", None), ("lead", "Export lead", "codex", "top"), ("builder", "Export part", "claudeAgent", "lead"), ("helper", "A helper", "claudeAgent", "builder"),
            ("coordinator", "All work", "coordinator", None), ("led", "Import lead", "codex", "coordinator"), ("alone", "A chat", "claudeAgent", None), ("a", "Loop a", "pi", "b"), ("b", "Loop b", "pi", "a"))}
        for tid, want in (("helper", "lead:Export lead"), ("lead", "lead:Export lead"), ("top", "lead:Top lead"), ("led", "coordinator"), ("alone", "unmapped:A chat"), ("a", "unmapped:Loop b"), ("gone", "unmapped:?")):
            with self.subTest(thread=tid):
                self.assertEqual(spend_map.workstream_of(threads, {"top", "lead", "led"}.__contains__, {}, tid)[0], want)

    def test_rework_uses_the_threads_seat_then_the_session_s_own_seat_line(self):
        for t3_seat, instance, head, want in (("lead", "codex", "Seat: builder", "lead"), ("", None, "Seat: **Builder**", "builder"), ("", None, "Seat: build", "builder"), ("", None, "Seat: implementation", "builder"),
                                              ("", None, "Seat: Review", "reviewer"), ("", None, "Seat: plan", "planner"), ("", None, "Seat: Lead", "lead"), ("", None, "Seat: Coordinator", "coordinator"),
                                              ("", "codex", "Seat: scout", "codex"), ("", "pi", "", "pi"), ("", "claudeAgent", None, "unseated")):
            with self.subTest(t3_seat=t3_seat, instance=instance, head=head):
                self.assertEqual(rework_common.seat_label(t3_seat, instance, head), want)

    def test_time_map_marks_child_threads_and_lists_a_thread_with_no_seat_under_its_instance(self):
        for tid, row, want in (("t", {"seat": "lead", "inst": "codex"}, "lead"), ("t", {"seat": "", "inst": "claudeAgent"}, "default-inst"), ("t", {"inst": "codex"}, "codex"), ("t", {}, "unknown"),
                               ("thread:delegated-task:1", {"seat": "reviewer", "inst": "codex"}, "dt:reviewer"), ("thread:subagent:1", {"inst": "claudeAgent"}, "agent-tool:default-inst"), ("thread:provider:1", {"inst": "pi"}, "agent-tool:pi")):
            with self.subTest(thread=tid, row=row):
                self.assertEqual(time_map.thread_seat(tid, row), want)

    def test_instruction_load_spells_a_seat_as_its_old_instance(self):
        for seat, want in (("lead", "seat-lead"), ("reviewer", "seat-reviewer"), ("coordinator", "coordinator"), ("", "codex")):
            with self.subTest(seat=seat):
                self.assertEqual(instruction_load.thread_label(seat, "codex"), want)


if __name__ == "__main__":
    unittest.main()
