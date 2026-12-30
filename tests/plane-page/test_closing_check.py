"""plane-item transition --state Done: every thing the owner asked for or approved needs an ending, which a fresh reviewer model checks (workflow_clients/reviewer_read.py).

The real script runs against the stand-in Plane of test_plane_item.py, with made-up reviewer programs and a made-up T3 store.
"""
import datetime
import fcntl
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests/support"), str(ROOT / "tests/plane-page"), str(ROOT / "dot_local/share/agent-harness/workflow_clients")]
import t3_store  # noqa: E402
import test_plane_item as board  # noqa: E402
import reviewer_read  # noqa: E402

from reviewer_stub import NOTHING  # noqa: E402

CARD = "a" * 32


def moved(part, task):
    return {**NOTHING, "moved": [{"part": part, "task": task}]}


def left_out(part, word):
    return {**NOTHING, "left_out": [{"part": part, "word": word}]}


class ClosingTests(unittest.TestCase):
    setUp, env, run_script, rows, store, reader = (getattr(board.PlaneItemTests, name) for name in ("setUp", "env", "run_script", "rows", "store", "reader"))

    def close(self, has="The audit is done: 275 tasks read.", *more, item="WORK-1", **env):
        return self.run_script("transition", item, "--state", "Done", "--owner-has", has, *more, **env)

    def stays_open(self, result, *says):
        self.assertEqual((result.returncode, self.state["patches"], self.state["comments"].get("item-1", [])), (1, [], []), result.stdout + result.stderr)
        for text in says:
            self.assertIn(text, result.stderr)

    def closing(self):
        return board.runpy.run_path(str(board.SCRIPT))["plain_text"](self.state["comments"]["item-1"][-1]["comment_html"])

    def request(self, name, lines, choice="approve", closed=True, not_done=""):
        state = Path(self.tmp.name) / ".local/state"
        for folder in ("coordinator/intents", "coordinator/closeouts", "agent-ops", "agent-harness"):
            (state / folder).mkdir(parents=True, exist_ok=True)
        (state / "coordinator/intents" / (name + ".json")).write_text(json.dumps({"plane": "Plane: WORK-1", "repo": "a/b", "lines": lines}))
        (state / "coordinator/closeouts" / (name + ".json")).write_text(json.dumps({"lines": [{"line": lines[0], "not_done": not_done}]}))
        with (state / "agent-ops/workflows.jsonl").open("a") as log:
            log.write(json.dumps({"key": "land-intent-" + name, "choice": choice}) + "\n")
        if closed:
            with (state / "agent-harness/agent-reports.jsonl").open("a") as log:
                log.write(json.dumps({"stage": "closeout", "run": name}) + "\n")

    def card(self, by="Main", choice="leave-out"):
        chat = Path(self.tmp.name) / ".t3"
        (chat / "workflows").mkdir(parents=True, exist_ok=True)
        (chat / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t"')
        t3_store.add(chat, "orchestration_v2_projection_messages", message_id="m0", thread_id="t", role="user", created_at="2026-12-25T01:00:00Z",
                     payload_json=json.dumps(dict(createdBy="user", creationSource="web", text="3 yes")))
        t3_store.add(chat, "workflow_runs", run_id=CARD, workflow="decision", status="completed",
                     input_json=json.dumps(dict(key="k", decision="Leave the last 55 tasks unread?", choices=["leave-out", "read"])), result_json=json.dumps(dict(key="k", choice=choice, outcome="answered")))
        t3_store.add(chat, "workflow_steps", run_id=CARD, name="decision", status="completed",
                     result_json=json.dumps(dict(answeredBy=by, ownerMessage="m0", choice=choice, answeredAt="2026-12-25T01:05:00Z")))

    def test_a_job_with_a_thing_nobody_accounts_for_stays_open_and_the_thing_is_named(self):
        self.state["items"][0]["description_html"] = "<p>Read all 275 tasks.</p><p>Finished when: he has the report</p>"
        self.state["comments"]["item-9"] = []
        self.reviewers.answer({**NOTHING, "missing": ["55 of 275 tasks were left unread"]})
        self.stays_open(self.close("The report is there. 55 tasks were left unread on purpose."), "WORK-1 stays open", "55 of 275 tasks were left unread", "A reason of your own is not enough")
        asked = self.reviewers.asked()
        self.assertEqual(asked["task"], "Read all 275 tasks.\nFinished when: he has the report", "the whole text, not only the finish line")
        self.assertIn("55 tasks were left unread on purpose", asked["closing_text"])
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["error"], row["closing"], row["closing_missing"]), ("failed", "things without an ending", "missing", 1))
        self.assertNotIn("unread", self.log.read_text(), "the log holds no text of the item")
        self.stays_open(self.close("The report is there. 55 tasks were left unread on purpose."), "55 of 275")

    def test_a_job_where_everything_has_a_result_closes_at_the_first_try(self):
        self.assertEqual(self.close().returncode, 0)
        self.assertEqual(self.state["patches"], [("item-1", {"state": "s-done"})])
        self.assertEqual(self.closing(), "What the owner now has, checked against their words: The audit is done: 275 tasks read.")
        self.assertEqual(len(self.reviewers.calls()), 1)
        self.assertEqual((self.rows()[-1]["closing"], self.rows()[-1]["closing_model"]), ("complete", "model-one"))

    def test_a_thing_may_go_on_in_another_open_item_and_the_closing_text_says_so(self):
        self.state["items"][1]["description_html"] = "<p>Read the last 55 tasks</p>"
        self.reviewers.answer(moved("the last 55 tasks", "work-2"))
        self.assertEqual(self.close("220 read. The rest is WORK-2.").returncode, 0)
        self.assertEqual(self.reviewers.asked()["other_tasks"]["WORK-2"], {"title": "secret item title 2", "state": "unstarted", "text": "Read the last 55 tasks"})
        self.assertTrue(self.closing().endswith("\nGoes on in WORK-2: the last 55 tasks"), self.closing())

    def test_an_item_that_is_closed_unknown_or_the_same_takes_nothing_over(self):
        self.state["items"][1]["state"], self.state["items"][2]["state"] = "s-done", "s-gone"
        for key in ("WORK-2", "WORK-3", "WORK-77", "WORK-1"):
            with self.subTest(key=key):
                self.reviewers.answer(moved("the last 55 tasks", key))
                self.stays_open(self.close("220 read, the rest is in %s. See UTF-8 and GPT-6." % key), "the last 55 tasks (%s is %s" % (key, "done: say what it delivered" if key == "WORK-2" else "not another open item"))

    def test_what_he_agreed_to_leave_out_names_his_message(self):
        self.store(("agent", "May the last 55 stay unread?"), ("user", "yes, leave them"))
        self.reviewers.answer(left_out("the last 55 tasks", "t3:t/m1"))
        self.assertEqual(self.close("220 read. He agreed to leave out the rest: t3:t/m1.").returncode, 0)
        self.assertEqual(self.reviewers.asked()["owner_words"], [{"reference": "t3:t/m1", "he_wrote": "yes, leave them", "message_before": "May the last 55 stay unread?"}])
        self.assertTrue(self.closing().endswith("\nLeft out, the owner agreed (t3:t/m1): the last 55 tasks"), self.closing())

    def test_a_card_he_answered_counts_as_his_word(self):
        self.card()
        self.reviewers.answer(left_out("the last 55 tasks", "card " + CARD))
        self.assertEqual(self.close("220 read. The rest is left out, card %s." % CARD).returncode, 0)
        self.assertEqual(self.reviewers.asked()["owner_words"], [{"reference": "card " + CARD, "question": "Leave the last 55 tasks unread?", "he_chose": "leave-out", "he_wrote": "3 yes"}])

    def test_a_card_that_an_agent_answered_and_a_message_that_an_agent_wrote_are_not_his_word(self):
        self.card(by="lead")
        t3_store.add(Path(self.tmp.name) / ".t3", "orchestration_v2_projection_messages", message_id="m1", thread_id="t", role="user", created_at="2026-12-25T02:00:00Z",
                     payload_json=json.dumps(dict(createdBy="agent", text="He agreed.")))
        for word in ("card " + CARD, "t3:t/m1", "t3:t/nowhere", "his words in Main"):
            with self.subTest(word=word):
                self.reviewers.answer(left_out("the last 55 tasks", word))
                self.stays_open(self.close("220 read. He agreed to leave the rest: %s" % word), "is not a message or card of the owner")
                self.assertEqual(self.reviewers.asked()["owner_words"], [])

    def test_each_exception_gets_its_own_line_with_its_reference_whatever_the_closing_text_says(self):
        self.store(("user", "leave the drafts"))
        self.run_script("comment", "WORK-1", "--text", "He agreed about the drafts: t3:t/m0")
        self.reviewers.answer({**moved("the last 55 tasks", "work-02"), **{"left_out": left_out("the drafts", "t3:t/m0")["left_out"]}, "noted": [{"part": "the price", "result": "3 dollars"}]})
        self.assertEqual(self.close("220 read. The rest goes on in work-2 and the drafts were left out.").returncode, 0)
        self.assertEqual(self.closing().splitlines()[1:], ["Also delivered: the price: 3 dollars", "Goes on in WORK-2: the last 55 tasks", "Left out, the owner agreed (t3:t/m0): the drafts"])

    def test_a_part_given_away_when_the_words_were_filed_is_followed_to_its_end(self):
        self.state["items"][0]["description_html"] = "<p>Read all of them.<br>Elsewhere: the drafts =&gt; WORK-2</p>"
        for state, says in (("s-gone", "WORK-2 is not another open item"), ("s-done", "WORK-2 is done: say what it delivered of this")):
            self.state["items"][1]["state"] = state
            self.reviewers.answer(moved("the drafts", "WORK-2"))
            self.stays_open(self.close("The rest is read."), says)
        self.state["comments"]["item-2"] = [{"id": "z", "created_at": "2026-12-06T10:00:00Z", "comment_html": "<p>What the owner now has, checked against their words: five drafts were wrong</p>"}]
        self.reviewers.answer({**NOTHING, "noted": [{"part": "the drafts", "result": "five were wrong"}]})
        result = self.close("The rest is read.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("five drafts were wrong", self.reviewers.asked()["other_tasks"]["WORK-2"]["closed_with"])
        self.assertEqual(self.closing().splitlines()[1:], ["Also delivered: the drafts: five were wrong"])
        self.assertIn("Also delivered: the drafts: five were wrong", result.stdout, "the closing agent sends it up")
        self.assertNotIn("drafts", self.log.read_text(), "the log holds no text of the item")

    def test_every_spelling_of_the_key_is_the_same_item(self):
        self.request("r1", ["1. Every task is read, or goes on in work-3."])
        for spelling in ("WORK-1", "work-1", "WORK-01"):
            with self.subTest(spelling=spelling):
                self.state["items"][0]["state"] = "s-todo"
                self.assertEqual(self.close("Done. See WORK-1.", item=spelling).returncode, 0)
                asked = self.reviewers.asked()
                self.assertEqual((asked["approved_requests"][0]["lines"], list(asked["other_tasks"])), (["1. Every task is read, or goes on in work-3."], ["WORK-3"]))
        self.request("r2", ["1. No report yet."], closed=False)
        self.state["items"][0]["state"], self.state["patches"][:] = "s-todo", []
        self.assertEqual((self.close(item="WORK-01").returncode, self.state["patches"]), (1, []), "an approved request without a report holds it too")

    def test_the_whole_final_report_reaches_the_reader(self):
        self.request("r1", ["1. " + "long " * 60 + "END"])
        report = Path(self.tmp.name) / ".local/state/coordinator/closeouts/r1.json"
        rows = {"asked": [{"words": "his words", "not_done": "not seen"}], "lines": [{"line": "1. " + "long " * 60 + "END", "not_done": "later"}],
                "examples": [{"example": "an example", "evidence": ["live"], "not_done": ""}], "observations": {"live": {"kind": "installation", "result": "", "action": "See it at night"}, "tried": {"kind": "use", "result": "It took 3 seconds", "action": "Tried it"}}}
        rows["asked"].append({"words": "how long does it take?", "evidence": ["tried"], "not_done": ""})
        report.write_text(json.dumps(rows))
        self.assertEqual(self.close().returncode, 0)
        self.assertEqual(self.reviewers.asked()["final_reports"], ["The owner: his words -> NOT DONE: not seen", "The owner: how long does it take? -> SEEN: It took 3 seconds", "1. " + "long " * 60 + "END -> NOT DONE: later", "an example -> STILL TO BE SEEN: See it at night"])
        self.state["items"][0]["state"] = "s-todo"
        report.with_name("r1.json.new.json").write_text(json.dumps({"lines": [{"line": "new form", "not_done": "x"}]}))
        self.assertEqual(self.close().returncode, 0)
        self.assertEqual(self.reviewers.asked()["final_reports"], ["new form -> NOT DONE: x"], "the report in the new form replaces the old one")
        report.with_name("r1.json.new.json").write_text("{")
        self.state["items"][0]["state"], self.state["patches"][:] = "s-todo", []
        result = self.close()
        self.assertEqual((result.returncode, "cannot be read" in result.stderr, self.state["patches"]), (1, True, []))
        for file in (report, report.with_name("r1.json.new.json")):
            file.unlink()
        self.assertEqual(self.close().returncode, 0)
        self.assertIn("not on this computer", self.reviewers.asked()["final_reports"][0])

    def test_what_changes_while_the_model_reads_keeps_the_job_open_and_the_next_try_reads_it(self):
        self.request("r1", ["1. Every task is read."])
        report = Path(self.tmp.name) / ".local/state/coordinator/closeouts/r1.json"
        script, text = [sys.executable, str(board.SCRIPT)], "Read. The drafts go on in WORK-2."

        def changed(*command):
            self.reviewers.during(*command)
            result = self.close(text)
            self.assertEqual((result.returncode, self.state["items"][0]["state"] == "s-done", "close it again" in result.stderr, self.rows()[-1]["closing"]), (1, False, True, "changed"), result.stderr)
            self.assertEqual(self.state["comments"].get("item-1", []), [])
            (self.reviewers.folder / "during").unlink()
        self.reviewers.answer(moved("the drafts", "WORK-2"))
        changed(*script, "add", "WORK-1", "--said", "off-t3: call", "--words", "also tell me the cost", "--finished-when", "he knows the cost")
        self.reviewers.answer({**moved("the drafts", "WORK-2"), "missing": ["the cost"]})
        self.assertIn("- the cost", self.close(text).stderr)
        self.assertIn("also tell me the cost", self.reviewers.asked()["task"])
        text += " It cost 3 dollars."
        self.reviewers.answer(moved("the drafts", "WORK-2"))
        changed(sys.executable, "-c", "import pathlib, sys; f = pathlib.Path(sys.argv[1]); f.write_text(f.read_text().replace('\"not_done\": \"\"', '\"not_done\": \"55 are open\"'))", str(report))
        changed(*script, "transition", "WORK-2", "--state", "Cancelled", "--goes-on", "WORK-3")
        self.stays_open_after(self.close(text), "WORK-2 is not another open item")
        text = text.replace("WORK-2", "WORK-3")
        self.reviewers.answer(moved("the drafts", "WORK-3"))
        self.assertEqual(self.close(text).returncode, 0)
        self.assertEqual(self.reviewers.asked()["final_reports"], ["1. Every task is read. -> NOT DONE: 55 are open"])
        self.assertTrue(self.closing().endswith("Read. The drafts go on in WORK-3. It cost 3 dollars.\nGoes on in WORK-3: the drafts"), self.closing())

    def stays_open_after(self, result, says):
        self.assertEqual((result.returncode, self.state["items"][0]["state"] == "s-done", self.state["comments"].get("item-1", [])), (1, False, []))
        self.assertIn(says, result.stderr)

    def test_a_note_sent_again_after_its_job_was_finished_leaves_no_open_part_there(self):
        note = ("comment", "WORK-1", "--text", 'Michael said "also tell me the cost"')
        self.assertEqual(self.run_script(*note, **self.reader("the cost")).returncode, 1)
        self.assertEqual(self.run_script("add", "WORK-1", "--said", "off-t3: call", "--words", "make the list longer", "--finished-when", "the list is longer", **self.reader()).returncode, 0)
        self.assertEqual(self.close().returncode, 0)
        before = json.dumps([self.state["items"][0], self.state["comments"]])
        result = self.run_script(*note, **self.reader("the cost"))
        self.assertIn("open it again first", result.stderr)
        self.assertEqual(json.dumps([self.state["items"][0], self.state["comments"]]), before)
        self.run_script("transition", "WORK-1", "--state", "In Progress")
        self.assertEqual(self.run_script(*note, **self.reader("the cost")).returncode, 0)
        self.assertTrue(self.state["items"][0]["description_html"].endswith("<p>No place yet: the cost</p>"))

    def test_nobody_else_can_write_from_the_last_look_to_the_end_of_a_finish(self):
        test, seen = self, []

        class Watched(board.FakePlane):
            def handle_any(self, method):
                with test.log.with_name("plane-item.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        free = True
                    except BlockingIOError:
                        free = False
                seen.append((bool(test.reviewers.calls()), method, self.path.partition("?")[0].rstrip("/").rpartition("/")[2], free))
                return super().handle_any(method)
        self.server.RequestHandlerClass = Watched
        self.assertEqual(self.close().returncode, 0)
        after = [row[1:] for row in seen if row[0]]
        self.assertEqual([row for row in after if row[2]], [], "everything after the reading is done with the lock")
        self.assertIn(("GET", "issues", False), after, "the last look")
        self.assertEqual(after[-2:], [("POST", "comments", False), ("PATCH", "item-1", False)])
        seen.clear()
        self.run_script("transition", "WORK-1", "--state", "In Progress")
        self.assertEqual(self.run_script("add", "WORK-1", "--said", "off-t3: call", "--words", "the cost too", "--finished-when", "he knows it", **self.reader()).returncode, 0)
        self.assertEqual([row[1:] for row in seen[-3:]], [("GET", "WORK-1", False), ("GET", "states", False), ("PATCH", "item-1", False)], "adding reads the item and its state again and writes, all with the same lock")

    def test_a_wish_for_a_job_that_is_finished_meanwhile_is_not_saved_there(self):
        env = self.reader()
        reader = Path(self.tmp.name) / "reader"
        finish = [sys.executable, str(board.SCRIPT), "transition", "WORK-1", "--state", "Done", "--owner-has", "The audit is done."]
        reader.write_text("import subprocess\nsubprocess.run(%r, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)\n" % finish + reader.read_text())
        result = self.run_script("add", "WORK-1", "--said", "off-t3: call", "--words", "also tell me the cost", "--finished-when", "he knows the cost", **env)
        self.assertEqual((result.returncode != 0, self.state["items"][0]["state"]), (True, "s-done"), result.stderr)
        self.assertIn("open it again first", result.stderr)
        self.assertNotIn("the cost", json.dumps(self.state["items"][0]))

    def test_a_result_that_only_a_report_in_the_earlier_form_holds_reaches_the_reader_and_the_comment(self):
        self.request("r1", ["1. Every task is read."])
        report = Path(self.tmp.name) / ".local/state/coordinator/closeouts/r1.json"
        report.write_text(json.dumps({"asked": [{"words": "what does it cost?", "proof": "It costs 3 dollars", "not_done": ""}],
                                      "lines": [{"line": "1. Every task is read.", "proof": "220 were read, the drafts go on in WORK-2", "not_done": ""}], "examples": [{"example": "an example", "test": "t", "proof": "", "not_done": "later"}]}))
        self.reviewers.answer({**NOTHING, "noted": [{"part": "the price", "result": "3 dollars"}]})
        self.assertEqual(self.close().returncode, 0)
        asked = self.reviewers.asked()
        self.assertEqual(asked["final_reports"], ["The owner: what does it cost? -> SEEN: It costs 3 dollars", "1. Every task is read. -> SEEN: 220 were read, the drafts go on in WORK-2", "an example -> NOT DONE: later"])
        self.assertEqual(list(asked["other_tasks"]), ["WORK-2"], "a task that only the result names is followed")
        self.assertTrue(self.closing().endswith("\nAlso delivered: the price: 3 dollars"), self.closing())

    def test_the_reader_gets_the_approved_lines_and_what_the_reports_call_not_done(self):
        self.request("r1", ["1. Every task is read."], not_done="55 are kept for WORK-2")
        self.request("r2", ["1. Never approved."], choice="stop")
        self.run_script("comment", "WORK-1", "--text", "First part is live.")
        self.assertEqual(self.close().returncode, 0)
        asked = self.reviewers.asked()
        self.assertEqual((asked["approved_requests"], asked["final_reports"]), ([{"lines": ["1. Every task is read."], "not_part_of_it": []}], ["1. Every task is read. -> NOT DONE: 55 are kept for WORK-2"]))
        self.assertIn("First part is live.", asked["earlier_notes"][0])
        self.assertEqual(list(asked["other_tasks"]), ["WORK-2"], "a task that only a report names is there too")

    def test_the_next_model_reads_when_one_fails_or_talks_nonsense(self):
        for one, two in ((None, None), ("I cannot say", '{"missing": "none"}'), ('{"missing": []}', '{"missing": [], "moved": [{}], "noted": [], "left_out": []}')):
            with self.subTest(one=one):
                self.state["items"][0]["state"] = "s-todo"
                self.reviewers.answer(NOTHING, claude=one, codex=two)
                self.assertEqual(self.close().returncode, 0)
                self.assertEqual([call["app"] for call in self.reviewers.calls()[-3:]], ["claude", "codex", "agy"])
                self.assertEqual((self.rows()[-1]["closing_model"], [name for name, _ in self.rows()[-1]["closing_tried"]]), ("model-three", ["one", "two"]))

    def test_the_job_stays_open_only_when_no_model_answers(self):
        self.reviewers.answer(None)
        self.stays_open(self.close(), "no reviewer model could compare", "Try again later")
        self.assertEqual((self.rows()[-1]["closing"], self.rows()[-1]["closing_tried"][0]), ("unavailable", ["one", "exit 1"]))
        (Path(self.tmp.name) / ".config/agent-harness/seat-models.json").unlink()
        self.stays_open(self.close(), "seat file")

    def test_the_closing_agent_cannot_skip_the_reading(self):
        self.reviewers.answer({**NOTHING, "missing": ["the report"]})
        off = Path(self.tmp.name) / ".config/agent-harness/plane-compare.off"
        off.touch()
        self.stays_open(self.close(WORDS_CHECK_RUNNER="echo '{}'"), "the report")
        self.assertEqual(len(self.reviewers.calls()), 1)

    def test_the_owners_word_that_an_item_may_be_finished_is_looked_up(self):
        self.store(("user", "WORK-1 may be closed"), ("agent", "I would close it"))
        for word in ("let it be, message 7", "let it be t3:t/m1", "let it be t3:t/nowhere"):
            self.stays_open(self.close("It is rare now.", "--signed-off", word), "owner's own message")
        self.assertEqual(self.close("It is rare now.", "--signed-off", "may be closed t3:t/m0").returncode, 0)
        self.assertIn("t3:t/m0", self.reviewers.asked()["owner_words"][0]["reference"])

    def test_every_program_gets_a_fresh_reading_without_tools_that_write(self):
        for app, others in (("claude", {}), ("codex", {"claude": None}), ("agy", {"claude": None, "codex": None})):
            self.state["items"][0]["state"] = "s-todo"
            self.reviewers.answer(NOTHING, **others)
            self.assertEqual(self.close().returncode, 0)
            argv = self.reviewers.calls()[-1]["argv"]
            self.assertEqual(self.reviewers.calls()[-1]["app"], app)
            for part in {"claude": ["model-one", "--no-session-persistence", "low", "--tools"], "codex": ["model-two", "read-only", "--ephemeral", 'model_reasoning_effort="medium"'], "agy": ["model-three", "medium", "--settings", reviewer_read.NO_TOOLS]}[app]:
                self.assertIn(part, argv)


    def test_the_chat_of_a_reading_is_deleted_and_no_other(self):
        brain = Path(self.tmp.name) / ".gemini/antigravity-cli/brain"
        (brain / "11111111-0000-0000-0000-000000000000").mkdir(parents=True)
        for answer in (NOTHING, None):
            with self.subTest(answer=answer):
                self.state["items"][0]["state"] = "s-todo"
                self.reviewers.answer(answer, claude=None, codex=None)
                self.assertEqual(self.close().returncode, 1 if answer is None else 0)
                self.assertEqual([folder.name for folder in brain.iterdir()], ["11111111-0000-0000-0000-000000000000"])
                cleaned = self.reviewers.folder / "cleaned"
                self.assertEqual(cleaned.read_text(), "conversations clean --yes 00000000-0000-0000-0000-000000000000")
                cleaned.unlink()

    def test_the_order_of_the_models_follows_the_plans(self):
        at = lambda hours: (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours)).isoformat()  # noqa: E731
        plan = lambda app, left: {"driver": app, "limits": {"checkedAt": at(0), "windows": [{"kind": "weekly", "label": "Weekly", "remainingPercent": left, "resetsAt": at(50)}]}}  # noqa: E731
        self.reviewers.answer(None)
        for plans, order in (([], ["claude", "codex", "agy"]), ([plan("claudeAgent", 0), plan("antigravity", 60)], ["agy", "codex", "claude"])):
            self.reviewers.limits(plans)
            self.stays_open(self.close())
            self.assertEqual([call["app"] for call in self.reviewers.calls()[-3:]], order)


class RoomTests(unittest.TestCase):
    NOW = 1_800_000_000.0

    def at(self, hours):
        return datetime.datetime.fromtimestamp(self.NOW + hours * 3600, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def account(self, app, left, hours, session=None, read=0, label="Weekly", session_hours=1):
        windows = [{"kind": "weekly", "label": label, "remainingPercent": left, "resetsAt": self.at(hours)}]
        if session is not None:
            windows.append({"kind": "session", "label": "Session", "remainingPercent": session, "resetsAt": self.at(session_hours)})
        return {"driver": app, "limits": {"checkedAt": self.at(read), "windows": windows}}

    def test_the_plan_with_most_of_its_week_left_for_each_hour_comes_first(self):
        room = lambda *accounts: reviewer_read.room(accounts, "codex", self.NOW)  # noqa: E731
        self.assertEqual(room(self.account("codex", 50, 100)), (2, 0.5))
        self.assertEqual(room(self.account("codex", 50, 100), self.account("codex", 90, 90)), (2, 1.0), "the better of two accounts")
        for text, account in (("used up", self.account("codex", 0, 50)), ("a run could stop half way", self.account("codex", 90, 50, session=14))):
            self.assertEqual(room(account), (0, 0), text)
        self.assertEqual(room(self.account("codex", 90, 90, session=14, session_hours=-1)), (2, 1.0), "that window has already started again")
        for text, account in (("an old reading", self.account("codex", 90, 50, read=-3)), ("another app", self.account("agy", 90, 50)), ("one model only", self.account("codex", 90, 50, label="Large")), ("the week is over", self.account("codex", 90, -1))):
            self.assertEqual(room(account), (1, 0), text)
        self.assertEqual(room({"driver": "codex"}, self.account("codex", 0, 50)), (0, 0), "a damaged reading is passed over")


if __name__ == "__main__":
    unittest.main()
