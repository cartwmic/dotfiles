"""standing.py inputs: what the daily check reads, at its command line on a made-up T3 store: the owner's messages and the answers to them, and no other talk.

Run: python3 tests/auditing-obligations/test_standing_threads.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import datetime
import json
import shlex
import unittest
from pathlib import Path

import test_standing as world  # its store and clock; imported whole, so its tests do not run again here


class OwnerSide(unittest.TestCase):
    def setUp(self):
        self.w = world.World()
        self.w.thread("t-main", "Main", json.dumps({"createdBy": "user"}))

    def at(self, minutes, k=0):
        """A time in the window of run k."""
        return world.iso(self.w.window(k)[0] + datetime.timedelta(minutes=minutes))

    def owner(self, minutes, text, thread="t-main", run=None, **kw):
        self.w.msg(self.at(minutes), thread, text, run=run, **kw)

    def agent(self, minutes, text, thread="t-main", run=None, **kw):
        self.w.msg(self.at(minutes), thread, text, by="agent", run=run, **kw)

    def answer(self, minutes, text, thread="t-main", run=None):
        self.agent(minutes, text, thread, run, role="assistant")

    def read(self, info):
        """{thread: [(author, text)]} as the files of a run hold it."""
        files = {r["thread_id"]: json.loads(Path(r["file"]).read_text()) for r in world.tsv_rows(Path(info["out"]) / "THREADS.tsv")}
        self.assertEqual(sorted(p.name for p in (Path(info["out"]) / "threads").iterdir()), sorted(f"{world.standing.safe(t)}.json" for t in files))
        return {t: [(m["author"], m["text"]) for m in f["messages"]] for t, f in files.items()}

    def settled(self, k):
        """Run k, done: the next window starts where its window ends."""
        _, s, _ = self.w.cycle(k, new=[("an ask", None)], verdicts={"an ask": "DONE"})
        self.assertEqual(s.returncode, 0, s.stderr)

    def test_only_the_threads_the_owner_wrote_in_are_read_whatever_their_title(self):
        self.owner(1, "move the export", run="r-a")
        self.answer(2, "moved", run="r-a")
        self.owner(3, "and here", "t-lead", run="r-b")
        self.answer(4, "here too", "t-lead", run="r-b")
        for n in range(5):
            self.w.thread(f"t-agents-{n}", "Main" if n == 0 else f"Builder {n}", json.dumps({"createdBy": "agent"}))
            self.agent(5, "Seat: Builder. Own the import.", f"t-agents-{n}", run=f"r-{n}")
            self.answer(6, "on it", f"t-agents-{n}", run=f"r-{n}")
        info = self.w.inputs(0)
        self.assertEqual(self.read(info), {"t-main": [("owner", "move the export"), ("answer to the owner", "moved")], "t-lead": [("owner", "and here"), ("answer to the owner", "here too")]})
        self.assertEqual(info["counts"]["threads"], 2)

    def test_a_message_an_agent_or_a_tool_sent_into_the_thread_and_its_answer_are_not_read(self):
        self.agent(1, "the build is done", run="r-1")
        self.answer(2, "noted, the build is done", run="r-1")
        self.owner(3, "what is open?", run="r-2")
        self.answer(4, "two things", run="r-2")
        self.w.msg(self.at(5), "t-main", "a card was answered", by="system", run="r-3")
        self.answer(6, "I pass it on", run="r-3")
        self.owner(7, "a notice", run="r-4", payload={"notification": {"source": {"kind": "monitor"}}})
        self.answer(8, "the notice is read", run="r-4")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "what is open?"), ("answer to the owner", "two things")]})

    def test_the_owners_outside_sign_in_is_the_owner_and_any_other_sign_in_is_not(self):
        self.agent(1, "from the voice assistant", run="r-1", sender="message:mcp:client%3Aowner-1:")
        self.answer(2, "I start it", run="r-1")
        self.agent(3, "from another outside client", run="r-2", sender="message:mcp:client%3Aother:")
        self.agent(4, "an id that only begins alike", run="r-3", sender="message:mcp:client%3Aowner-12:")
        self.assertEqual(self.w.inputs(0)["wake"], False)   # no file: no outside sign-in is the owner
        sign_in = Path.home() / ".config/agent-harness/owner-sign-in"
        sign_in.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(sign_in.unlink)
        sign_in.write_text("\n")
        self.assertEqual(self.w.inputs(0)["wake"], False)
        sign_in.write_text("owner-1\n")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "from the voice assistant"), ("answer to the owner", "I start it")]})

    def test_an_answer_belongs_to_the_last_message_of_the_owner_before_it_in_its_run(self):
        self.agent(1, "the build is done", run="r-1")
        self.answer(2, "noted", run="r-1")
        self.owner(3, "steered into the agent's run", run="r-1")
        self.owner(4, "queued behind it", run="r-2")
        self.answer(5, "to the steered one", run="r-1")
        self.answer(6, "to the queued one", run="r-2")
        self.assertEqual([text for _, text in self.read(self.w.inputs(0))["t-main"]], ["steered into the agent's run", "queued behind it", "to the steered one", "to the queued one"])

    def test_an_answer_after_the_end_of_the_window_goes_with_its_message_and_is_read_once(self):
        day = 24 * 60
        self.owner(day - 1, "late in the day", run="r-1")
        self.answer(day + 1, "answered the next day", run="r-1")
        self.owner(day + 2, "one more thing", run="r-1")
        self.answer(day + 3, "that too", run="r-1")
        self.assertEqual([t for _, t in self.read(self.w.inputs(0))["t-main"]], ["late in the day", "answered the next day"])
        self.settled(0)
        self.assertEqual([t for _, t in self.read(self.w.inputs(1))["t-main"]], ["one more thing", "that too"])

    def notice(self, minutes, run, of=None, text="T3: it finished"):
        """T3's own message that a helper is done; it starts a run. T3 names the run that started the helper (`of`), or for some kinds of helper and background job no run."""
        self.agent(minutes, text, run=run, payload={"delegatedCompletion": {"parentRunId": of, "generation": 1}} if of else {"notification": {"outcome": "completed"}})

    def words(self, n=0):
        return [t for _, t in self.read(self.w.inputs(n)).get("t-main", [])]

    def test_an_answer_given_after_a_helper_finished_is_read_once(self):
        for named in (True, False):
            with self.subTest(named=named):
                self.setUp()
                self.owner(1, "sort the list", run="r-1")
                self.answer(2, "a helper does it", run="r-1")
                self.notice(7, "r-2", "r-1" if named else None)
                self.answer(8, "here is the list", run="r-2")
                self.notice(9, "r-3", "r-2" if named else None)
                self.answer(10, "and its summary", run="r-3")
                self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "sort the list"), ("answer to the owner", "a helper does it"), ("answer to the owner", "here is the list"),
                                                                         ("answer to the owner", "and its summary")]})

    def test_a_helper_that_failed_and_of_which_nobody_told_the_owner_leaves_no_answer(self):
        self.owner(1, "sort the list", run="r-1")
        self.notice(7, "r-2", "r-1", "T3: it failed")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "sort the list")]})

    def test_what_a_helper_of_an_agents_run_brings_is_not_read_and_the_owners_own_helper_is(self):
        self.owner(1, "sort the list", run="r-1")
        self.agent(2, "please build it", run="r-2")
        self.answer(3, "a helper builds it", run="r-2")
        self.notice(4, "r-3", "r-2")
        self.answer(5, "the build is done", run="r-3")
        self.notice(6, "r-4", "r-1")
        self.answer(7, "here is the list", run="r-4")
        self.assertEqual(self.words(), ["sort the list", "here is the list"])

    def test_an_answer_after_a_notice_is_in_the_window_of_the_message_that_started_the_helper(self):
        day = 24 * 60
        self.owner(day - 1, "late in the day", run="r-1")
        self.owner(day + 1, "one more thing", run="r-2")
        self.notice(day + 2, "r-3", "r-1")
        self.answer(day + 3, "done the next day", run="r-3")
        self.notice(day + 4, "r-4", "r-2")
        self.answer(day + 5, "that too", run="r-4")
        self.assertEqual(self.words(0), ["late in the day", "done the next day"])
        self.settled(0)
        self.assertEqual(self.words(1), ["one more thing", "that too"])

    def test_an_answer_is_read_with_each_of_two_questions_in_the_run_that_started_the_helper(self):
        day = 24 * 60
        self.owner(day - 1, "sort the list", run="r-1")
        self.owner(day + 1, "in plain words please", run="r-1")
        self.notice(day + 2, "r-2", "r-1")
        self.answer(day + 3, "here is the list", run="r-2")
        self.assertEqual(self.words(0), ["sort the list", "here is the list"])
        self.settled(0)
        self.assertEqual(self.words(1), ["in plain words please", "here is the list"])

    def test_an_answer_is_read_when_the_notice_lands_in_a_run_that_an_agent_started(self):
        self.owner(1, "sort the list", run="r-1")
        self.agent(2, "is the build done?", run="r-2")
        self.answer(3, "yes, it is", run="r-2")
        self.notice(4, "r-2", "r-1")
        self.answer(5, "here is the list", run="r-2")
        self.notice(6, "r-3", "r-2")
        self.answer(7, "and its summary", run="r-3")
        self.assertEqual(self.words(), ["sort the list", "here is the list", "and its summary"])

    def test_a_notice_that_names_no_run_is_not_counted_when_an_agent_wrote_after_the_owner(self):
        self.owner(1, "sort the list", run="r-1")
        self.agent(2, "please watch the build", run="r-2")
        self.notice(3, "r-3")
        self.answer(4, "the build is done", run="r-3")
        self.assertEqual(self.words(), ["sort the list"])

    def test_no_words_of_the_owner_wakes_nothing_however_much_the_agents_wrote(self):
        for n in range(50):
            self.agent(n, f"report {n}", run=f"r-{n}")
            self.answer(n, f"noted {n}", run=f"r-{n}")
        info = self.w.inputs(0)
        self.assertEqual(info["wake"], False)
        self.assertIn("the owner wrote nothing", info["text"])

    def test_a_window_of_several_days_holds_the_messages_of_every_day(self):
        self.settled(0)
        for day in (1, 2, 3):
            self.w.msg(self.at(60, day), "t-main", f"day {day}")
        self.assertEqual(self.read(self.w.inputs(3)), {"t-main": [("owner", f"day {day}") for day in (1, 2, 3)]})

    def test_helper_steward_and_workflow_threads_are_not_read(self):
        for tid, title, payload in (("t-helper", "A", {"lineage": {"relationshipToParent": "subagent"}}), ("t-delegated", "A", {"delegatedFrom": {"threadId": "t-main"}}),
                                    ("workflow:1", "A", {}), ("t-steward", "steward-daily", {})):
            self.w.thread(tid, title, json.dumps(payload))
            self.owner(1, "please", tid)
        self.assertEqual(self.w.inputs(0)["wake"], False)

    def test_a_thread_archived_since_is_still_read(self):
        self.w.thread("t-old", "A", archived_at="2030-01-02")
        self.owner(1, "please", "t-old")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-old": [("owner", "please")]})

    def test_the_extraction_workers_see_who_wrote_each_message_and_when_whatever_headings_it_holds(self):
        self.owner(1, "move the export", run="r-a")
        self.answer(2, "# Done\n\nIt runs first.\n\n## Next\n\nI will tell you tomorrow.", run="r-a")
        out = self.w.inputs(0)["out"]
        r = support.run("adapt_inputs.py", out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text()))
        self.assertEqual(r.returncode, 0, r.stderr)
        [source] = world.tsv_rows(Path(out) / "SOURCES.tsv")
        self.assertEqual((source["kind"], source["units"]), ("thread", "2"))
        text = (Path(out) / source["file"]).read_text()
        self.assertIn(f"## message 1 at {self.at(1)} [written by: owner]\n\nmove the export\n", text)
        self.assertIn(f"## message 2 at {self.at(2)} [written by: answer to the owner]\n\n# Done\n", text)

    def test_coordinator_replies_are_read_only_when_configured_and_ignore_incoming_messages(self):
        coord = "mcp:t-coord-uuid"
        self.w.thread(coord, "Coordinator", json.dumps({"createdBy": "agent"}))
        self.w.thread("t-other-agent", "Reviewer 1", json.dumps({"createdBy": "agent"}))
        self.agent(1, "steward-obligations: unvouched leads", thread=coord, run="r-1")
        self.answer(2, "Saved the rule in memory for future launches.", thread=coord, run="r-1")
        self.agent(3, "a notice", thread=coord, run="r-2", payload={"notification": {"outcome": "completed"}})
        self.answer(4, "If I read the board again, I will split it.", thread=coord, run="r-2")
        self.agent(5, "Seat: Reviewer", thread="t-other-agent", run="r-3")
        self.answer(6, "Reviewer note should stay unread.", thread="t-other-agent", run="r-3")
        self.assertEqual(self.w.inputs(0)["wake"], False)
        coord_file = Path(support.STATE) / "agent-ops" / "coordinator-thread-id"
        coord_file.parent.mkdir(parents=True, exist_ok=True)
        coord_file.write_text("t-coord-uuid\n")
        self.addCleanup(lambda: coord_file.unlink(missing_ok=True))
        info = self.w.inputs(0)
        self.assertEqual(info["wake"], True)
        self.assertIn("answers to them: 0", info["text"])
        self.assertIn("coordinator replies: 2", info["text"])
        self.assertEqual(self.read(info), {
            coord: [
                ("coordinator", "Saved the rule in memory for future launches."),
                ("coordinator", "If I read the board again, I will split it."),
            ]
        })
        out = info["out"]
        r = support.run("adapt_inputs.py", out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text()))
        self.assertEqual(r.returncode, 0, r.stderr)
        [source] = world.tsv_rows(Path(out) / "SOURCES.tsv")
        adapted = (Path(out) / source["file"]).read_text()
        self.assertIn("[written by: coordinator]", adapted)
        self.assertNotIn("steward-obligations: unvouched leads", adapted)

    def test_coordinator_replies_respect_window_and_use_coordinator_label_when_owner_writes_there(self):
        coord = "mcp:t-coord-mix"
        self.w.thread(coord, "Coordinator", json.dumps({"createdBy": "agent"}))
        self.owner(1, "what changed?", thread=coord, run="r-1")
        self.answer(2, "saved the rule in memory", thread=coord, run="r-1")
        self.agent(3, "from a lead", thread=coord, run="r-2")
        self.answer(4, "noted the relay for next sessions", thread=coord, run="r-2")
        self.answer(24 * 60 + 5, "after window reply", thread=coord, run="r-1")
        info = self.w.inputs(0, env={"AGENT_COORDINATOR_THREAD_ID": "t-coord-mix"})
        self.assertEqual(self.read(info), {
            coord: [
                ("owner", "what changed?"),
                ("coordinator", "saved the rule in memory"),
                ("coordinator", "noted the relay for next sessions"),
            ]
        })
        self.settled(0)
        info1 = self.w.inputs(1, env={"AGENT_COORDINATOR_THREAD_ID": "t-coord-mix"})
        self.assertEqual(self.read(info1), {coord: [("coordinator", "after window reply")]})

    def test_coordinator_reply_streaming_across_window_boundary_is_read_in_next_window(self):
        coord = "mcp:t-coord-stream"
        self.w.thread(coord, "Coordinator", json.dumps({"createdBy": "agent"}))
        self.answer(10, "completed before cutoff", thread=coord, run="r-1")
        world.t3_store.add_column(self.w.t3, world.TABLES + "messages", "updated_at", copy_from="created_at")
        world.t3_store.add(
            self.w.t3, world.TABLES + "messages",
            message_id="m-stream", thread_id=coord, run_id="r-2", role="assistant",
            created_at=self.at(24 * 60 - 1), updated_at=self.at(24 * 60 - 1), streaming=1,
            payload_json=json.dumps({"createdBy": "agent", "text": "still streaming"}),
        )
        info0 = self.w.inputs(0, env={"AGENT_COORDINATOR_THREAD_ID": coord})
        self.assertEqual(self.read(info0), {coord: [("coordinator", "completed before cutoff")]})
        self.settled(0)
        world.t3_store.update(
            self.w.t3, world.TABLES + "messages", "message_id", "m-stream",
            streaming=0, updated_at=self.at(24 * 60 + 2),
            payload_json=json.dumps({"createdBy": "agent", "text": "finished after cutoff"}),
        )
        info1 = self.w.inputs(1, env={"AGENT_COORDINATOR_THREAD_ID": coord})
        self.assertEqual(self.read(info1), {coord: [("coordinator", "finished after cutoff")]})

    def test_active_lead_threads_are_read_for_standing_promises_and_other_agent_seats_are_not(self):
        self.w.thread("t-lead-active", "Lead: Change B", json.dumps({"createdBy": "agent"}))
        self.agent(1, "Seat: Lead — Opus 4.7. Implement Change B.", thread="t-lead-active", run="r-1")
        self.answer(2, "From now on I will always verify CI before merging.", thread="t-lead-active", run="r-1")
        self.w.thread("t-reviewer", "Reviewer", json.dumps({"createdBy": "agent"}))
        self.agent(3, "Seat: Reviewer. Check diff.", thread="t-reviewer", run="r-2")
        self.answer(4, "Looks good.", thread="t-reviewer", run="r-2")
        self.w.thread("t-steward-lead", "steward-obligations", json.dumps({"createdBy": "agent"}))
        self.agent(5, "Seat: Lead. Audit.", thread="t-steward-lead", run="r-3")
        self.answer(6, "SETTLED", thread="t-steward-lead", run="r-3")
        self.w.thread("workflow:wf-lead", "Lead workflow", json.dumps({"createdBy": "agent"}))
        self.agent(7, "Seat: Lead. Workflow.", thread="workflow:wf-lead", run="r-4")
        self.answer(8, "Done.", thread="workflow:wf-lead", run="r-4")

        info = self.w.inputs(0)
        self.assertEqual(info["wake"], True)
        self.assertIn("lead replies: 1", info["text"])
        self.assertEqual(self.read(info), {
            "t-lead-active": [("lead", "From now on I will always verify CI before merging.")]
        })
        out = info["out"]
        r = support.run("adapt_inputs.py", out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text()))
        self.assertEqual(r.returncode, 0, r.stderr)
        [source] = world.tsv_rows(Path(out) / "SOURCES.tsv")
        adapted = (Path(out) / source["file"]).read_text()
        self.assertIn("[written by: lead]", adapted)
        self.assertNotIn("Seat: Lead — Opus 4.7", adapted)

    def test_active_lead_thread_merges_owner_messages_and_coordinator_triggered_lead_promises(self):
        lead = "t-lead-mixed"
        self.w.thread(lead, "Lead: Change B", json.dumps({"createdBy": "agent"}))
        self.agent(1, "Seat: Lead — Opus 4.7. Implement Change B.", thread=lead, run="r-0")
        self.owner(2, "Please prioritize the stop hook fix.", thread=lead, run="r-1")
        self.answer(3, "Got it, doing the stop hook fix first.", thread=lead, run="r-1")
        self.agent(4, "Coordinator: also watch PR #3172 checks.", thread=lead, run="r-2")
        self.answer(5, "I will keep watching PR #3172 until checks pass and report back.", thread=lead, run="r-2")
        self.answer(24 * 60 + 5, "Next window follow-up.", thread=lead, run="r-2")

        info = self.w.inputs(0)
        self.assertEqual(info["wake"], True)
        self.assertIn("lead replies: 2", info["text"])
        self.assertEqual(self.read(info), {
            lead: [
                ("owner", "Please prioritize the stop hook fix."),
                ("lead", "Got it, doing the stop hook fix first."),
                ("lead", "I will keep watching PR #3172 until checks pass and report back."),
            ]
        })
        self.settled(0)
        info1 = self.w.inputs(1)
        self.assertEqual(self.read(info1), {lead: [("lead", "Next window follow-up.")]})


if __name__ == "__main__":
    unittest.main()
