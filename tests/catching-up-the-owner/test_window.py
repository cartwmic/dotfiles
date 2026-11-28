"""window.py on made-up session records: where the window starts, and what is left behind.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_window.py'
"""
import support  # first: keeps the run out of the real logs
import json
import unittest
from pathlib import Path

U, A = "user", "assistant"
OWN_EARLY = "Early note from the owner about the report colours"
OWN_LAST = "Please look at the export timing and tell me what you find"
OWN_REQUEST = "What moved while I was away"
FROM_THE_PAGE = "From the page you sent, run the export first"
UNMARKED = "Reviewer note: this one is an agent's report with no marker"


def mixed(path, extra=()):
    return support.record(path, [
        support.turn(U, "2030-01-01T09:00:00.000Z", OWN_EARLY),
        support.turn(A, "2030-01-01T09:10:00.000Z", support.said("Working on it.")),
        support.turn(U, "2030-01-01T09:20:00.000Z", "Builder finished: the export now runs first."),
        support.turn(U, "2030-01-01T09:30:00.000Z", "From the coordinator: the child has started."),
        support.turn(U, "2030-01-01T09:40:00.000Z", "Coordinator note: the check is green."),
        support.turn(U, "2030-01-01T09:50:00.000Z", "<system-reminder>The date is today.</system-reminder>"),
        support.turn(U, "2030-01-01T10:00:00.000Z", OWN_LAST),
        support.turn(U, "2030-01-01T10:10:00.000Z", "A helper finished.", origin={"kind": "task-notification"}),
        *extra,
        support.turn(U, "2030-01-01T10:20:00.000Z", "Builder finished: the second step."),
        support.turn(U, "2030-01-01T10:25:00.000Z", "From builder export-fix: status report."),
        support.turn(U, "2030-01-01T10:30:00.000Z", OWN_REQUEST),
    ])


def with_unmarked_report(path):
    return mixed(path, [support.turn(U, "2030-01-01T10:15:00.000Z", UNMARKED)])


def owner_starts_with_from_the(path):
    return support.record(path, [
        support.turn(U, "2030-01-01T09:00:00.000Z", OWN_EARLY),
        support.turn(U, "2030-01-01T10:00:00.000Z", FROM_THE_PAGE),
        support.turn(U, "2030-01-01T10:30:00.000Z", OWN_REQUEST),
    ])


def old_owner_then_only_agents(path):
    return support.record(path, [
        support.turn(U, "2030-01-01T10:00:00.000Z", OWN_LAST),
        support.turn(A, "2030-01-02T10:00:00.000Z", support.said("Still working.")),
        support.turn(U, "2030-01-03T10:00:00.000Z", "Builder finished: the third step."),
        support.turn(U, "2030-01-03T11:00:00.000Z", "Builder (Haiku) says the export is done."),
        support.turn(U, "2030-01-03T12:00:00.000Z", "Builder reports: the fourth step."),
        support.turn(U, "2030-01-03T13:00:00.000Z", "Builder x7 (tools): the fifth step."),
        support.turn(U, "2030-01-03T14:00:00.000Z", "Builder, PR 9 is ready."),
        support.turn(U, "2030-01-04T10:00:00.000Z", OWN_REQUEST),
    ])


def request_is_first_message(path):
    return support.record(path, [
        support.turn(A, "2030-01-01T09:00:00.000Z", support.said("Session opened.")),
        support.turn(U, "2030-01-01T09:30:00.000Z", "Builder finished: the first step."),
        support.turn(U, "2030-01-01T10:00:00.000Z", OWN_REQUEST),
    ])


# name, record builder, --before, extra args, expected exit, expected (start, basis, ids of his messages from the start)
CASES = [
    ("his last own message among builder, coordinator and system lines", mixed, "2030-01-01T10:30:00Z", [], 0, ("2030-01-01T10:00:00Z", "owner-message", 1)),
    ("an unmarked agent report is taken for his message", with_unmarked_report, "2030-01-01T10:30:00Z", [], 0, ("2030-01-01T10:15:00Z", "owner-message", 1)),
    ("the caller marks that report and the start moves back", with_unmarked_report, "2030-01-01T10:30:00Z", ["--agent-prefix", "Reviewer note"], 0, ("2030-01-01T10:00:00Z", "owner-message", 1)),
    ("his own message that starts with From the is still his", owner_starts_with_from_the, "2030-01-01T10:30:00Z", [], 0, ("2030-01-01T10:00:00Z", "owner-message", 1)),
    ("his last message is days back, past the first two tries", old_owner_then_only_agents, "2030-01-04T10:00:00Z", [], 0, ("2030-01-01T10:00:00Z", "owner-message", 1)),
    ("the request is his first message of the session", request_is_first_message, "2030-01-01T10:00:00Z", [], 0, ("2030-01-01T09:00:00Z", "session-start", 0)),
    ("nothing in the record before the request", mixed, "2030-01-01T08:00:00Z", [], 1, None),
]


class WindowTest(unittest.TestCase):
    def test_the_window_start_and_his_messages_from_it_for_each_shape_of_record(self):
        for name, build, before, extra, code, expect in CASES:
            with self.subTest(name):
                work = support.scratch_dir()
                rec = build(work / "record.jsonl")
                r = support.run("window.py", rec, "--before", before, "--out", work / "out", *extra)
                self.assertEqual(r.returncode, code, r.stderr)
                if expect is None:
                    self.assertFalse((work / "out" / "WINDOW-START.json").exists())
                    continue
                start, basis, count = expect
                info = json.loads((work / "out" / "WINDOW-START.json").read_text())
                self.assertEqual((info["start"], info["basis"], info["request"]), (start, basis, before))
                self.assertEqual(r.stdout.strip(), f"window: start={start} basis={basis} request={before} owner_messages={count}")
                messages = [json.loads(l) for l in (work / "out" / "OWNER-MESSAGES.jsonl").read_text().splitlines()]
                self.assertEqual(len(messages), count)
                self.assertTrue(all(m["time"] >= start and m["time"] < before for m in messages))
                for secret in (OWN_LAST, OWN_REQUEST, UNMARKED, FROM_THE_PAGE):
                    self.assertNotIn(secret, r.stdout + r.stderr)
                self.assertFalse((work / "out" / "cut-scratch").exists())

    def test_a_record_that_is_not_there_or_a_time_that_is_not_one_is_refused_with_exit_2(self):
        work = support.scratch_dir()
        for args in ([work / "none.jsonl", "--before", "2030-01-01T10:00:00Z"], [mixed(work / "r.jsonl"), "--before", "tomorrow-ish"]):
            r = support.run("window.py", *args, "--out", work / "out")
            self.assertEqual(r.returncode, 2, r.stdout)


if __name__ == "__main__":
    unittest.main()
