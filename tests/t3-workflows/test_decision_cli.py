#!/usr/bin/env python3
"""The three decision commands, black box, against a fake t3 (DECISION_T3_BIN): decision-answer, decision-open, coordinator-digest.

Each command runs from its source file (dot_local/bin/executable_*), so scripts/check-untested-hunks.py traces its lines in place.
Nothing sleeps: the timeout test blocks on a FIFO nobody writes to, and only --timeout ends the wait.
Every test writes its log and state to a temp folder, never to the real ~/.local/state.

    python3 tests/t3-workflows/test_decision_cli.py
"""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ANSWER = REPO / "dot_local/bin/executable_decision-answer"
OPEN = REPO / "dot_local/bin/executable_decision-open"
DIGEST = REPO / "dot_local/bin/executable_coordinator-digest"

# What a fake t3 does: it logs its argv and stdin as one JSON line, then prints FAKE_REPLY (stdout), FAKE_ERR (stderr) and exits FAKE_EXIT.
FAKE_HEADER = """#!{python}
import json, os, sys
_stdin = sys.stdin.read()
with open(os.environ["FAKE_T3_LOG"], "a", encoding="utf-8") as _log:
    _log.write(json.dumps({{"argv": sys.argv[1:], "stdin": _stdin}}) + "\\n")
"""
FAKE_REPLY = """sys.stdout.write(os.environ.get("FAKE_REPLY", ""))
sys.stderr.write(os.environ.get("FAKE_ERR", ""))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

CARD = {
    "runId": "run-1", "name": "decision",
    "request": {
        "title": "k1: Merge PR 12?",
        "data": {
            "key": "k1", "decision": "Merge PR 12?", "recommendation": "merge",
            "choices": [
                {"value": "pick", "description": "a fine one"},
                {"value": "merge", "description": "   ", "requireReason": True},
                "other",
                {"value": "bare"},
                {"value": "nodesc", "description": None},
                "plain",
                {"value": "reasoned", "description": "with words", "requireReason": True},
            ],
        },
        "links": [{"label": "PR", "url": "https://example.test/pr/12"}, {"url": "https://example.test/no-label"}],
    },
}
PAYLOAD = {"key": "k1", "decision": "Merge PR 12?", "recommendation": "merge", "choices": ["yes", "no"], "replyThreadId": "reply-thread", "urgent": False}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="decision-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "decision-cli.jsonl"
        self.calls = self.tmp / "t3-calls.jsonl"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("DECISION_T3_BIN", "T3CODE_CLI_PATH", "AGENT_COORDINATOR_THREAD_ID", "DECISION_CLI_LOG", "XDG_STATE_HOME")}
        self.env.update(DECISION_CLI_LOG=str(self.log), XDG_STATE_HOME=str(self.tmp / "state"), FAKE_T3_LOG=str(self.calls))
        self.t3 = self.fake_t3(FAKE_REPLY)
        self.env["DECISION_T3_BIN"] = str(self.t3)
        # open-items --match stands in as "no open gate" (decision-open checks for a duplicate before it starts a card); nothing reaches host state.
        self.open_items = self.tmp / "open-items-stub"
        self.open_items.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
        self.open_items.chmod(0o755)
        self.env["OPEN_ITEMS_BIN"] = str(self.open_items)

    def fake_t3(self, body, name="t3", prefix=""):
        path = self.tmp / name
        path.write_text(FAKE_HEADER.format(python=sys.executable) + prefix + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_cmd(self, script, args=(), stdin="", env=None):
        e = dict(self.env)
        for key, value in (env or {}).items():
            if value is None:
                e.pop(key, None)
            else:
                e[key] = value
        return subprocess.run([sys.executable, str(script), *args], input=stdin, capture_output=True, text=True, env=e, timeout=120)

    def records(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def last(self):
        return self.records()[-1]

    def t3_calls(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()] if self.calls.exists() else []

    def replies(self, stdout="", code=0, stderr=""):
        return {"FAKE_REPLY": stdout, "FAKE_EXIT": str(code), "FAKE_ERR": stderr}


class Answer(Base):
    def send(self, *extra, stdin="", env=None):
        return self.run_cmd(ANSWER, ["send", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1", "--choice", "pick", *extra], stdin=stdin, env=env)

    def test_list_prints_each_card_with_its_choices_descriptions_reasons_other_and_links(self):
        r = self.run_cmd(ANSWER, ["list"], env=self.replies(json.dumps([CARD, {"runId": "r9", "name": "n9"}])))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("runId: r9   name: n9", r.stdout, "a card without a request shows (none), it does not crash")
        for line in ("1. k1: Merge PR 12?", "Recommendation: merge", "     - pick: a fine one", "     - merge (needs a reason)",
                     "     - other (say what you want, needs a reason)", "     - bare", "     - nodesc", "     - plain",
                     "     - reasoned: with words (needs a reason)", "     - PR: https://example.test/pr/12", "     - https://example.test/no-label",
                     "runId: run-1   name: decision"):
            self.assertIn(line, r.stdout)
        self.assertNotIn("None", r.stdout)
        self.assertNotIn(" - :", r.stdout)
        self.assertEqual(self.last()["outcome"], "ok")

    def test_exclude_run_drops_a_card_before_numbering_even_when_its_text_has_blank_lines(self):
        other = json.loads(json.dumps(CARD))
        other["runId"] = "run-2"
        other["request"]["data"]["key"] = "k2"
        other["request"]["data"]["decision"] = "Second?\n\nWith a blank line"
        r = self.run_cmd(ANSWER, ["list", "--exclude-run", "run-1"], env=self.replies(json.dumps([CARD, other])))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("k1", r.stdout)
        self.assertTrue(r.stdout.startswith("1. k2: Second?"), r.stdout[:80])
        self.assertIn("runId: run-2", r.stdout)

    def test_list_says_nothing_is_open_for_an_empty_list(self):
        r = self.run_cmd(ANSWER, ["list"], env=self.replies("[]"))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Nothing is open."))
        self.assertEqual(self.last()["outcome"], "empty")

    def test_has_key_is_0_when_open_and_2_when_not(self):
        cards = self.replies(json.dumps([CARD]))
        hit = self.run_cmd(ANSWER, ["list", "--has-key", "k1"], env=cards)
        miss = self.run_cmd(ANSWER, ["list", "--has-key", "k9"], env=cards)
        empty = self.run_cmd(ANSWER, ["list", "--has-key", "k1"], env=self.replies("[]"))
        self.assertEqual((hit.returncode, miss.returncode, empty.returncode), (0, 2, 2))
        self.assertEqual([self.records()[i]["outcome"] for i in (0, 1, 2)], ["ok", "not-open", "not-open"])

    def test_a_t3_failure_or_bad_output_fails_closed_for_list_and_has_key(self):
        bad = [
            ("t3 exits 1", self.replies("[]", code=1, stderr="boom")),
            ("t3 prints no JSON", self.replies("not json")),
            ("t3 prints an object, not an array", self.replies("{}")),
            ("t3 prints nothing", self.replies("")),
            ("t3 cannot start", {"DECISION_T3_BIN": str(self.tmp / "missing-t3")}),
        ]
        for what, env in bad:
            for args in (["list"], ["list", "--has-key", "k1"]):
                with self.subTest(what=what, args=args):
                    r = self.run_cmd(ANSWER, args, env=env)
                    self.assertEqual(r.returncode, 1, "fail closed: never 0 (empty) and never 2 (not open)")
                    self.assertEqual(self.last()["outcome"], "cli-error")
                    self.assertIn("decision-answer:", r.stderr)

    def test_a_delivered_answer_exits_0_and_prints_the_word(self):
        for word in ("Delivered.", "Already delivered."):
            with self.subTest(word=word):
                r = self.send(env=self.replies(word + "\n"))
                self.assertEqual((r.returncode, r.stdout.strip()), (0, word))
                self.assertEqual(self.last()["outcome"], "ok")

    def test_a_kept_answer_exits_3_and_prints_the_kept_line(self):
        r = self.send(env=self.replies("Kept until a run waits for it.\n"))
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "Kept until a run waits for it."))
        self.assertEqual(self.last()["outcome"], "kept-not-delivered")

    def test_any_other_output_on_exit_0_is_a_cli_error(self):
        for text in ("Something else.\n", ""):
            with self.subTest(text=text):
                r = self.send(env=self.replies(text))
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.last()["outcome"], "cli-error")

    def test_refusals_are_input_refused_and_other_failures_are_cli_errors(self):
        for text in ("the choice does not fit what the run offers", "a reason is needed: needs a reason", "value is not valid JSON"):
            with self.subTest(refusal=text):
                r = self.send(env=self.replies(code=1, stderr=text))
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.last()["outcome"], "input-refused")
                self.assertIn(text, r.stderr)
        r = self.send(env=self.replies(code=1, stderr="Thread was not found."))
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))
        r = self.send(env={"DECISION_T3_BIN": str(self.tmp / "missing-t3")})
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))

    def test_the_reason_comes_from_stdin_only_and_reaches_t3_byte_for_byte(self):
        marker = self.tmp / "injected"
        note = "it's \"quoted\" $(touch %s) `touch %s`\\slash\nsecond line\n" % (marker, marker)
        r = self.send("--reason-stdin", stdin=note, env=self.replies("Delivered.\n"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(marker.exists(), "the reason is data, never run")
        argv = self.t3_calls()[0]["argv"]
        self.assertEqual(argv[:8], ["workflow", "signal", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1"])
        self.assertEqual(json.loads(argv[8]), {"choice": "pick", "reason": note[:-1]}, "one trailing newline is dropped, the rest kept")
        self.assertTrue(self.last()["has_reason"])
        self.assertNotIn("quoted", self.log.read_text(encoding="utf-8"), "the log never holds the reason")
        self.send("--reason-stdin", stdin="a\n\n", env=self.replies("Delivered.\n"))
        self.assertEqual(json.loads(self.t3_calls()[1]["argv"][8])["reason"], "a\n")

    def test_without_reason_stdin_no_reason_is_sent(self):
        self.send(env=self.replies("Delivered.\n"))
        self.assertEqual(json.loads(self.t3_calls()[0]["argv"][8]), {"choice": "pick"})
        self.assertFalse(self.last()["has_reason"])

    def test_a_usage_error_exits_64_and_is_logged(self):
        r = self.run_cmd(ANSWER, ["send", "--run", "run-1"])
        self.assertEqual(r.returncode, 64)
        self.assertEqual(self.last()["outcome"], "usage-error")
        self.assertEqual(self.t3_calls(), [], "t3 is not called for a bad call")

    def test_t3_can_be_found_by_t3code_cli_path_or_on_path(self):
        env = {"DECISION_T3_BIN": None, "T3CODE_CLI_PATH": str(self.t3), "FAKE_REPLY": "[]"}
        self.assertEqual(self.run_cmd(ANSWER, ["list"], env=env).stdout.strip(), "Nothing is open.")
        env = {"DECISION_T3_BIN": None, "T3CODE_CLI_PATH": None, "PATH": str(self.tmp), "FAKE_REPLY": "[]"}
        self.assertEqual(self.run_cmd(ANSWER, ["list"], env=env).stdout.strip(), "Nothing is open.")

    def test_an_unwritable_log_warns_once_and_keeps_the_exit_code(self):
        r = self.run_cmd(ANSWER, ["list"], env={"DECISION_CLI_LOG": "/dev/null/decision-cli.jsonl", "FAKE_REPLY": "[]"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "Nothing is open.")
        self.assertEqual(r.stderr.count("could not write the call log"), 1)

    def test_help_exits_0_and_logs_nothing(self):
        r = self.run_cmd(ANSWER, ["--help"])
        self.assertEqual(r.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_with_no_log_path_set_the_log_goes_under_the_state_dir(self):
        r = self.run_cmd(ANSWER, ["list"], env={"DECISION_CLI_LOG": None, "FAKE_REPLY": "[]"})
        self.assertEqual(r.returncode, 0, r.stderr)
        default = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "decision-cli.jsonl"
        self.assertEqual(len(default.read_text(encoding="utf-8").splitlines()), 1)


class Open(Base):
    def open(self, stdin=json.dumps(PAYLOAD), env=None):
        return self.run_cmd(OPEN, stdin=stdin, env=env)

    def test_the_envelope_and_the_flat_run_both_open_and_the_start_is_the_documented_command(self):
        envelope = json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}, "steps": []})
        r = self.open(env=self.replies(envelope))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Card open: run run-1."))
        argv = self.t3_calls()[0]["argv"]
        self.assertEqual(argv[:6], ["workflow", "start", "decision", "--key", "k1", "--json"])
        self.assertEqual(json.loads(argv[7]), PAYLOAD)
        r = self.open(env=self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})))
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"))

    def test_with_no_log_path_set_the_log_goes_under_the_state_dir(self):
        envelope = json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}, "steps": []})
        r = self.open(env={**self.replies(envelope), "DECISION_CLI_LOG": None})
        self.assertEqual(r.returncode, 0, r.stderr)
        default = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "decision-cli.jsonl"
        self.assertEqual(len(default.read_text(encoding="utf-8").splitlines()), 1)

    def match_stub(self, body):
        stub = self.tmp / "open-items-match"
        stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        stub.chmod(0o755)
        return {"OPEN_ITEMS_BIN": str(stub)}

    def workflow_rows(self):
        path = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "workflows.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_a_card_on_an_open_gate_is_refused_with_exit_3_and_starts_no_run(self):
        env = self.match_stub("echo '{\"gate\": \"run-g:approve-plan\", \"rule\": \"item\"}'")
        r = self.open(env=env)
        self.assertEqual((r.returncode, self.t3_calls()), (3, []), r.stderr)
        self.assertIn("already has its line in Main: run-g:approve-plan", r.stderr)
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("refused-duplicate", 3))
        rows = self.workflow_rows()
        dup = next(row for row in rows if row["outcome"] == "dup-refused")
        self.assertEqual({k: dup[k] for k in ("workflow", "run", "stage", "item", "gate", "rule")},
                         {"workflow": "decision-open", "run": "run-g", "stage": "decision-open", "item": None, "gate": "run-g:approve-plan", "rule": "item"})
        recommended = next(row for row in rows if row["outcome"] == "gate-recommended")
        self.assertEqual({k: recommended[k] for k in ("workflow", "run", "stage", "gate", "text", "by", "source")},
                         {"workflow": "gate-recommend", "run": "run-g", "stage": "gate-recommend", "gate": "run-g:approve-plan",
                          "text": "merge", "by": "reply-thread", "source": "decision-refused"})
        self.assertTrue(all(row["utc"] and row["workflow"] and row["stage"] for row in rows))

    def test_a_card_whose_link_is_an_open_gate_link_is_refused_and_open_items_gets_the_links(self):
        seen = self.tmp / "match-stdin.json"
        env = self.match_stub(f"cat > '{seen}'\necho '{{\"gate\": \"run-g:approve-plan\", \"rule\": \"link\"}}'")
        payload = dict(PAYLOAD, links=[{"label": "PR", "url": "https://example.test/pr/12"}])
        r = self.open(stdin=json.dumps(payload), env=env)
        self.assertEqual((r.returncode, self.t3_calls()), (3, []), r.stderr)
        self.assertEqual(json.loads(seen.read_text(encoding="utf-8"))["links"], payload["links"])
        dup = next(row for row in self.workflow_rows() if row["outcome"] == "dup-refused")
        self.assertEqual((dup["rule"], dup["gate"]), ("link", "run-g:approve-plan"))
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("refused-duplicate", 3))

    def test_separate_opens_the_card_and_writes_a_dup_override_row(self):
        env = self.match_stub("echo '{\"gate\": \"run-g:approve-plan\", \"rule\": \"item\"}'")
        r = self.run_cmd(OPEN, ["--separate"], stdin=json.dumps(PAYLOAD), env=self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})) | env)
        self.assertEqual((r.returncode, len(self.t3_calls())), (0, 1), r.stderr)
        override = next(row for row in self.workflow_rows() if row["outcome"] == "dup-override")
        self.assertEqual((override["card"], override["run"], override["stage"]), ("run-2", "run-2", "decision-open"))

    def test_a_failing_match_opens_the_card_and_writes_dup_check_failed(self):
        env = self.match_stub("echo 'open-items broke' >&2; exit 1")
        r = self.open(env={**self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})), **env})
        self.assertEqual((r.returncode, len(self.t3_calls())), (0, 1), r.stderr)
        failed = next(row for row in self.workflow_rows() if row["outcome"] == "dup-check-failed")
        self.assertEqual((failed["run"], failed["stage"], failed["item"]), (None, "decision-open", None))
        self.assertIn("open-items broke", failed["detail"])

    def test_off_exits_0_and_off_undelivered_exits_1(self):
        off = json.dumps({"run": {"status": "completed", "endedAt": "2026-12-09T00:00:00Z", "result": {"outcome": "off"}}})
        r = self.open(env=self.replies(off))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.last()["outcome"], "off")
        undelivered = json.dumps({"run": {"status": "completed", "endedAt": None, "result": {"outcome": "off-undelivered"}}})
        r = self.open(env=self.replies(undelivered))
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))

    def test_an_ended_run_exits_2_so_the_key_is_bumped(self):
        cases = [{"status": "waiting", "endedAt": "2026-12-09T00:00:00Z"}] + [
            {"status": s, "endedAt": None} for s in ("completed", "stopped", "skipped", "cancelled")]
        for run in cases:
            with self.subTest(run=run):
                r = self.open(env=self.replies(json.dumps({"run": run})))
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("bump n", r.stderr)
                self.assertEqual(self.last()["outcome"], "already-ended")

    def test_paused_or_unknown_status_fails_closed_with_1(self):
        for status in ("paused", "queued-somewhere"):
            with self.subTest(status=status):
                r = self.open(env=self.replies(json.dumps({"run": {"status": status, "endedAt": None}})))
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.last()["outcome"], "cli-error")

    def test_a_t3_failure_or_a_reply_that_is_not_an_object_fails_closed_with_1(self):
        for env in (self.replies("{}", code=1, stderr="boom"), self.replies("not json"), self.replies("[1]"), self.replies("")):
            r = self.open(env=env)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertEqual(self.last()["outcome"], "cli-error")

    def test_bad_stdin_is_a_usage_error_64_and_t3_is_not_called(self):
        for stdin in ("not json", "[1]", json.dumps({"decision": "no key"}), json.dumps({"key": ""}), json.dumps({"key": "  "})):
            with self.subTest(stdin=stdin):
                r = self.open(stdin=stdin)
                self.assertEqual(r.returncode, 64)
                self.assertEqual(self.last()["outcome"], "usage-error")
        self.assertEqual(self.t3_calls(), [])

    def test_the_log_line_has_the_key_and_status_but_no_card_text(self):
        self.open(env=self.replies(json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}})))
        rec = self.last()
        self.assertEqual((rec["cmd"], rec["action"], rec["key"], rec["run_id"], rec["t3_reply"], rec["outcome"], rec["exit"]),
                         ("decision-open", "open", "k1", "run-1", "waiting", "ok", 0))
        self.assertNotIn("Merge PR 12", self.log.read_text(encoding="utf-8"))


class Digest(Base):
    def digest(self, *args, env=None):
        return self.run_cmd(DIGEST, list(args), env=env)

    def setUp(self):
        super().setUp()
        self.env["AGENT_COORDINATOR_THREAD_ID"] = "coord-1"

    def test_it_sends_the_digest_request_to_the_coordinator_and_prints_the_reply(self):
        r = self.digest(env=self.replies(json.dumps({"status": "completed", "reply": "FYI one\nFYI two\n"})))
        self.assertEqual((r.returncode, r.stdout), (0, "FYI one\nFYI two\n"))
        call = self.t3_calls()[0]
        self.assertEqual(call["argv"], ["thread", "send", "--wait", "--json", "coord-1", "-"])
        self.assertEqual(call["stdin"], "Digest please: your FYIs since 24 hours ago. Reply with one digest.\n")
        self.assertEqual((self.last()["outcome"], self.last()["t3_reply"]), ("ok", "completed"))
        self.assertNotIn("FYI one", self.log.read_text(encoding="utf-8"), "the log never holds the digest")

    def test_the_since_text_goes_into_the_request(self):
        self.digest("--since", "yesterday 09:00", env=self.replies(json.dumps({"status": "completed", "reply": "x"})))
        self.assertIn("since yesterday 09:00.", self.t3_calls()[0]["stdin"])

    def test_the_thread_id_comes_from_the_state_file_when_the_env_has_none_or_a_bad_one(self):
        state = self.tmp / "state" / "agent-ops"
        state.mkdir(parents=True)
        (state / "coordinator-thread-id").write_text("coord-file\n", encoding="utf-8")
        ok = self.replies(json.dumps({"status": "completed", "reply": "x"}))
        self.digest(env=dict(ok, AGENT_COORDINATOR_THREAD_ID=None))
        self.digest(env=dict(ok, AGENT_COORDINATOR_THREAD_ID="bad id!"))
        self.assertEqual([c["argv"][4] for c in self.t3_calls()], ["coord-file", "coord-file"])

    def test_a_t3_that_cannot_start_exits_1(self):
        r = self.digest(env={"DECISION_T3_BIN": str(self.tmp / "missing-t3")})
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))

    def test_no_thread_id_at_all_exits_1_without_calling_t3(self):
        r = self.digest(env={"AGENT_COORDINATOR_THREAD_ID": None})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.last()["outcome"], "cli-error")
        self.assertEqual(self.t3_calls(), [])

    def test_a_bad_timeout_is_a_usage_error_64(self):
        for value in ("abc", "0", "-3", "nan", "inf"):
            with self.subTest(value=value):
                r = self.digest("--timeout=" + value)
                self.assertEqual(r.returncode, 64, r.stderr)
                self.assertEqual(self.last()["outcome"], "usage-error")

    def test_no_reply_is_an_error_1_and_nothing_is_printed_as_a_reply(self):
        cases = [
            self.replies(json.dumps({"status": "completed", "reply": ""})),
            self.replies(json.dumps({"status": "completed", "reply": None})),
            self.replies(json.dumps({"status": "needs_input", "reply": "half"})),
            self.replies(json.dumps({"status": "completed", "reply": "x"}), code=1, stderr="thread failed"),
            self.replies(json.dumps({"status": "completed", "reply": "x"}), code=2),
            self.replies("not json"),
        ]
        for env in cases:
            with self.subTest(env=env):
                r = self.digest(env=env)
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertIn("nothing was posted", r.stderr)
                self.assertEqual(self.last()["outcome"], "cli-error")

    def test_a_coordinator_that_never_answers_times_out_with_124_and_t3_group_is_killed(self):
        # t3 starts a child that holds its stdout and stderr open, then both block reading a FIFO nobody writes to.
        # Only --timeout ends the wait; the whole process group is killed, so the command returns promptly with 124.
        fifo = self.tmp / "never-written.fifo"
        os.mkfifo(fifo)
        try:
            child_code = "open(%r).read()" % str(fifo)
            self.fake_t3("import subprocess\nsubprocess.Popen([sys.executable, '-c', %r])\nopen(%r).read()\n" % (child_code, str(fifo)))
            r = self.digest("--timeout", "0.5")
        finally:
            fifo.unlink()
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertEqual(r.stderr.strip(), "Coordinator did not answer; nothing was posted.")
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("timeout", 124))

    def test_a_grandchild_that_left_the_group_cannot_hold_the_digest_past_the_timeout(self):
        # t3 forks a grandchild and puts it in its own session (os.setsid), so the group kill does not reach it. The grandchild takes an
        # exclusive fcntl.flock on lock_file, writes its pid to pid_file, and signals readiness by closing a sync pipe. Then it blocks on
        # a FIFO nobody writes to, with a 60-second alarm as a backstop. The test runs coordinator-digest --timeout 5, then probes
        # lock_file with LOCK_EX | LOCK_NB before cleanup: a held lock means the grandchild was still alive when the command returned.
        # The test kills the grandchild by pid in finally.
        fifo = self.tmp / "escaped-never-written.fifo"
        pid_file = self.tmp / "grandchild.pid"
        pid_tmp = self.tmp / "grandchild.pid.tmp"
        lock_file = self.tmp / "grandchild.lock"
        os.mkfifo(fifo)
        grandchild_pid = None
        pid_present = False
        alive = False
        fake_body = "\n".join([
            "import fcntl, signal",
            "r_fd, w_fd = os.pipe()",
            "pid = os.fork()",
            "if pid == 0:",
            "    os.close(r_fd)",
            "    os.setsid()",
            "    signal.alarm(60)",
            f"    lock_fd = os.open({str(lock_file)!r}, os.O_CREAT | os.O_WRONLY, 0o600)",
            "    fcntl.flock(lock_fd, fcntl.LOCK_EX)",
            f"    with open({str(pid_tmp)!r}, 'w', encoding='utf-8') as f: f.write(str(os.getpid()))",
            f"    os.replace({str(pid_tmp)!r}, {str(pid_file)!r})",
            "    os.close(w_fd)",
            f"    open({str(fifo)!r}).read()",
            "    os._exit(0)",
            "os.close(w_fd)",
            "os.read(r_fd, 1)",
            "os.close(r_fd)",
            f"open({str(fifo)!r}).read()",
            "",
        ])
        try:
            self.fake_t3(fake_body)
            r = self.digest("--timeout", "5")
            pid_present = pid_file.exists()
            if pid_present:
                grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
                with open(lock_file, "r+b") as lock_handle:
                    try:
                        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        alive = False
                    except BlockingIOError:
                        alive = True
        finally:
            fifo.unlink()
            if grandchild_pid is None and pid_file.exists():
                grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
            if grandchild_pid is not None:
                try:
                    os.kill(grandchild_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # the 60-second safety alarm already ended it
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertTrue(pid_present, "grandchild never started before --timeout")
        # Returning at --timeout leaves the grandchild blocked on the FIFO while it holds LOCK_EX, so the probe gets BlockingIOError
        # (alive). Had the command waited for the grandchild, its 60-second alarm would have ended it, and the kernel releases its flock
        # on exit even if it is an unreaped zombie, so the probe would get the lock (not alive).
        self.assertTrue(alive, "grandchild already exited; coordinator-digest did not return at --timeout")
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("timeout", 124))


class Logging(Base):
    def test_every_call_writes_one_line_with_an_id_and_the_fields(self):
        self.run_cmd(ANSWER, ["list"], env=self.replies("[]"))
        self.run_cmd(OPEN, stdin="not json")
        self.run_cmd(DIGEST, ["--timeout", "abc"])
        self.run_cmd(ANSWER, ["send", "--run", "run-1"])
        recs = self.records()
        self.assertEqual(len(recs), 4)
        self.assertEqual(len({r["id"] for r in recs}), 4, "one id per call")
        for rec in recs:
            self.assertTrue({"id", "ts", "cmd", "action", "key", "run_id", "wait", "signal_id", "choice", "has_reason", "t3_exit",
                             "t3_reply", "outcome", "exit", "duration_ms"} <= set(rec), rec)
        self.assertEqual([r["outcome"] for r in recs], ["empty", "usage-error", "usage-error", "usage-error"])


class WorkMacBoundary(unittest.TestCase):
    def test_the_three_commands_are_personal_only(self):
        sys.path.insert(0, str(REPO / "tests/profiles"))
        import test_coverage

        personal = test_coverage.managed("personal")
        work = test_coverage.managed("axon-work-computer")
        for path in (".local/bin/decision-answer", ".local/bin/decision-open", ".local/bin/coordinator-digest"):
            self.assertIn(path, personal)
            self.assertNotIn(path, work)


if __name__ == "__main__":
    unittest.main()
