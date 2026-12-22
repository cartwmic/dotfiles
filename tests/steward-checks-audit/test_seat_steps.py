"""What each audit-1116 script does with a thread's seat after the shared rule has named it. Plain values: no database, no script started.

Run: python3 tests/steward-checks-audit/test_seat_steps.py
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

AUDIT = Path(__file__).resolve().parents[2] / "dot_local" / "share" / "steward-checks" / "audit-1116"
os.environ.pop("AUDIT_COMPLETE_FROM", None)
sys.dont_write_bytecode = True
sys.path[:0] = [str(AUDIT / piece) for piece in ("A-spend-map", "B-rework", "C-time", "D-instructions")]
import instruction_load  # noqa: E402
import lead_rule  # noqa: E402  (the scripts put its folder on the path)
import rework_analysis  # noqa: E402
import rework_common  # noqa: E402
import spend_map  # noqa: E402
import t3_snapshot  # noqa: E402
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


class Reviewers(unittest.TestCase):
    """Threads on default instances, so only the seat or the title can tell a reviewer."""
    THREADS = {"thread:delegated-task:r": thread("codex", "Seat: Reviewer, x"), "thread:delegated-task:b": thread("codex", "Seat: Builder, x"), "mcp:launch:old": thread("seat-reviewer", "Go")}

    def seat_of(self, tid, instance):
        return thread_seats.seat_of(self.THREADS[tid], instance)

    def row(self, tid, title="Export", created="2026-12-03T10:00:00"):
        return {"id": tid, "title": title, "instance": self.THREADS[tid].instance, "created": created}

    def test_a_reviewer_thread_is_known_by_its_seat_or_its_title(self):
        for tid, title, want in (("thread:delegated-task:r", "Export", True), ("mcp:launch:old", "Export", True), ("thread:delegated-task:b", "Export", False),
                                 ("thread:delegated-task:b", "Re-check the export", True), ("thread:delegated-task:b", "Export review", True)):
            with self.subTest(thread=tid, title=title):
                self.assertEqual(rework_analysis.is_reviewer_thread(tid, self.row(tid, title), self.seat_of), want)

    def test_a_reviewer_is_left_out_of_the_search_for_replaced_threads(self):
        for tid, title, created, want in (("thread:delegated-task:b", "Export", "2026-12-03T10:00:00", True), ("thread:delegated-task:r", "Export", "2026-12-03T10:00:00", False), ("mcp:launch:old", "Export", "2026-12-03T10:00:00", False),
                                          ("thread:delegated-task:b", "Export review", "2026-12-03T10:00:00", False), ("thread:delegated-task:b", "Export", "2026-11-30T10:00:00", False)):
            with self.subTest(thread=tid, title=title, created=created):
                self.assertEqual(rework_analysis.may_be_replaced(self.row(tid, title, created), self.seat_of, START), want)


class RuleFile(unittest.TestCase):
    def test_the_rule_is_found_beside_the_audit_scripts_and_its_absence_stops_the_program(self):
        self.assertEqual(Path(lead_rule.rule_dir(str(AUDIT))), Path(thread_seats.__file__).resolve().parent)
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(SystemExit) as stop:
            lead_rule.rule_dir(str(Path(empty) / "steward-checks" / "audit-1116"))
        self.assertIn("thread_seats.py is missing", str(stop.exception.code))


class Labels(unittest.TestCase):
    def test_spend_map_takes_the_seat_from_the_thread_then_the_brief_and_says_which(self):
        for args, want in ((("lead", "seat-lead", "builder"), ("lead", "instance")), (("lead", "codex", "builder"), ("lead", "thread")), (("", "codex", "builder"), ("builder", "brief")), ((None, None, "unattributed"), ("unattributed", "brief")),
                           ((None, None, "lead"), ("lead", "brief")), (("", "claudeAgent", "lead"), ("unattributed", "brief")), ((None, None, "builder", "lead"), ("subagent of lead", "brief")), (("", "claudeAgent", "builder", "lead"), ("subagent of no-seat", "brief")),
                           (("lead", "codex", "builder", "planner"), ("subagent of lead", "thread")), (("reviewer", "seat-reviewer", "builder", "planner"), ("subagent of reviewer", "instance")),
                           ((None, None, "builder", "planner"), ("subagent of planner", "brief")), ((None, None, "builder", "unattributed"), ("subagent of no-seat", "brief"))):
            with self.subTest(args=args):
                self.assertEqual(spend_map.unit_seat(*args), want)

    def test_the_snapshot_stores_the_seat_of_every_thread_a_report_can_name(self):
        for ran, prs, updated, want in ((True, [], "", True), (False, ["pr"], "", True), (False, [], "2026-12-01T00:00:00", True), (False, [], "2026-11-30T23:59:59", False), (False, [], "", False)):
            with self.subTest(ran=ran, prs=prs, updated=updated):
                self.assertEqual(t3_snapshot.needs_seat(ran, {"prs": prs, "updated": updated}, START), want)

    def test_spend_map_puts_a_helper_under_the_nearest_lead_above_it(self):
        threads = {tid: {"title": title, "instance": instance, "parent": parent} for tid, title, instance, parent in (
            ("top", "Top lead", "claudeAgent", None), ("lead", "Export lead", "codex", "top"), ("builder", "Export part", "claudeAgent", "lead"), ("helper", "A helper", "claudeAgent", "builder"),
            ("coordinator", "All work", "coordinator", None), ("led", "Import lead", "codex", "coordinator"), ("alone", "A chat", "claudeAgent", None), ("a", "Loop a", "pi", "b"), ("b", "Loop b", "pi", "a"))}
        for tid, want in (("helper", "lead:Export lead"), ("lead", "lead:Export lead"), ("top", "lead:Top lead"), ("led", "coordinator"), ("alone", "unmapped:A chat"), ("a", "unmapped:Loop b"), ("gone", "unmapped:?")):
            with self.subTest(thread=tid):
                self.assertEqual(spend_map.workstream_of(threads, {"top", "lead", "led"}.__contains__, {}, tid)[0], want)

    def test_rework_uses_the_session_s_own_seat_line_only_without_a_thread(self):
        for t3_seat, instance, head, want in (("lead", "codex", "Seat: builder", "lead"), (None, None, "Seat: **Builder**", "builder"), (None, None, "Seat: build", "builder"), (None, None, "Seat: implementation", "builder"),
                                              (None, None, "Seat: Review", "reviewer"), (None, None, "Seat: plan", "planner"), (None, None, "Seat: Lead", "lead"), (None, None, "Seat: Coordinator", "coordinator"),
                                              ("", "codex", "Seat: Lead", "codex"), ("", "antigravity", "Seat: Lead", "unseated"), ("", "codex", "Seat: scout", "codex"), ("", "pi", "", "pi"), ("", "claudeAgent", None, "unseated")):
            with self.subTest(t3_seat=t3_seat, instance=instance, head=head):
                self.assertEqual(rework_common.seat_label(t3_seat, instance, head), want)

    def test_time_map_uses_a_session_s_own_seat_line_only_without_a_thread(self):
        native, tseat = {"known": ["t-lead", "codex"], "helper": ["t-helper", "claudeAgent"], "gone": ["t-gone", "claudeAgent"]}, {"t-lead": "lead", "t-helper": "default-inst"}
        for sid, sub, line, want in (("known", False, "builder", ("lead", "t3_native")), ("helper", False, "lead", ("default-inst", "t3_native")), ("gone", False, "lead", ("default-inst", "t3_native")),
                                     ("no thread", False, "lead", ("lead", "seat_line")), ("no thread", False, "scout", ("unknown", "none")), ("known", True, "lead", ("agent-tool-subagent", "subagent_file"))):
            with self.subTest(session=sid, sub=sub, line=line):
                self.assertEqual(time_map.session_seat({"sid": sid, "sub": sub, "seat_line": line}, native, tseat), want)

    def test_time_map_marks_child_threads_and_lists_a_thread_with_no_seat_under_its_instance(self):
        for tid, row, want in (("t", {"seat": "lead", "inst": "codex"}, "lead"), ("t", {"seat": "", "inst": "claudeAgent"}, "default-inst"), ("t", {"inst": "codex"}, "codex"), ("t", {}, "unknown"),
                               ("thread:delegated-task:1", {"seat": "reviewer", "inst": "codex"}, "dt:reviewer"), ("thread:subagent:1", {"inst": "claudeAgent"}, "agent-tool:default-inst"), ("thread:provider:1", {"inst": "pi"}, "agent-tool:pi")):
            with self.subTest(thread=tid, row=row):
                self.assertEqual(time_map.thread_seat(tid, row), want)

    def test_time_map_refuses_only_a_snapshot_from_before_threads_had_a_seat(self):
        run = [{"tid": "t"}]
        for name, threads, runs, want in (("empty", {}, [], False), ("old, it ran", {"t": {"prs": []}}, run, True), ("old, it has a pull request", {"t": {"prs": ["pr"]}}, [], True),
                                          ("new", {"t": {"prs": [], "seat": "lead"}}, run, False), ("new, no seat to name", {"t": {"prs": [], "seat": ""}}, run, False), ("new, a quiet thread is left without one", {"t": {"prs": []}}, [], False),
                                          ("a run of a thread that is gone", {}, run, False)):
            with self.subTest(name):
                self.assertEqual(time_map.lacks_seats({"threads": threads, "runs": runs}), want)

    def test_instruction_load_spells_a_seat_as_its_old_instance(self):
        for seat, want in (("lead", "seat-lead"), ("reviewer", "seat-reviewer"), ("coordinator", "coordinator"), ("", "codex")):
            with self.subTest(seat=seat):
                self.assertEqual(instruction_load.thread_label(seat, "codex"), want)


if __name__ == "__main__":
    unittest.main()
