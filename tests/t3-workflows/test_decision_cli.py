#!/usr/bin/env python3
"""The decision commands, black box, against a fake t3 (DECISION_T3_BIN): decision-answer, decision-open, decision-close and `change intent --ask`.

Every test writes its log and state to a temp folder, never to the real ~/.local/state.

    python3 tests/t3-workflows/test_decision_cli.py
"""
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SUPPORT = REPO / "tests/support"
if str(SUPPORT) not in sys.path:
    sys.path.insert(0, str(SUPPORT))
import inproc  # noqa: E402
import plan_record_fixture as fx  # noqa: E402

ANSWER = REPO / "dot_local/bin/executable_decision-answer"
OPEN = REPO / "dot_local/bin/executable_decision-open"
CHANGE = REPO / "dot_local/bin/executable_change"
_loader = importlib.machinery.SourceFileLoader("decision_open_under_test", str(OPEN))
OPEN_MODULE = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(OPEN_MODULE)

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
        self.open_items.write_text(f"#!{sys.executable}\n" + 'import sys\nsys.stdout.write("{}\\n")\n', encoding="utf-8")
        self.open_items.chmod(0o755)
        self.env["OPEN_ITEMS_BIN"] = str(self.open_items)

    def fake_t3(self, body, name="t3", prefix=""):
        path = self.tmp / name
        path.write_text(FAKE_HEADER.format(python=sys.executable) + prefix + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_cmd(self, script, args=(), stdin="", env=None, real=False):
        e = dict(self.env)
        for key, value in (env or {}).items():
            if value is None:
                e.pop(key, None)
            else:
                e[key] = value
        if real:
            return subprocess.run([sys.executable, str(script), *args], input=stdin, capture_output=True, text=True, env=e, timeout=120)
        return inproc.run(script, *args, input=stdin, env=e, timeout=120, isolated=False, bytecode=False)

    def records(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def last(self):
        return self.records()[-1]

    def t3_calls(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()] if self.calls.exists() else []

    def replies(self, stdout="", code=0, stderr=""):
        return {"FAKE_REPLY": stdout, "FAKE_EXIT": str(code), "FAKE_ERR": stderr}


class Answer(Base):
    def send(self, *extra, stdin="", env=None, real=False):
        return self.run_cmd(ANSWER, ["send", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1", "--choice", "pick", *extra],
                            stdin=stdin, env=env, real=real)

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
        r = self.send("--reason-stdin", stdin=note, env=self.replies("Delivered.\n"), real=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(marker.exists(), "the reason is data, never run")
        argv = self.t3_calls()[0]["argv"]
        self.assertEqual(argv[:8], ["workflow", "signal", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1"])
        self.assertEqual(json.loads(argv[8]), {"choice": "pick", "reason": note[:-1]}, "one trailing newline is dropped, the rest kept")
        self.assertTrue(self.last()["has_reason"])
        self.assertNotIn("quoted", self.log.read_text(encoding="utf-8"), "the log never holds the reason")
        self.send("--reason-stdin", stdin="a\n\n", env=self.replies("Delivered.\n"), real=True)
        self.assertEqual(json.loads(self.t3_calls()[1]["argv"][8])["reason"], "a\n")

    def test_without_reason_stdin_no_reason_is_sent(self):
        self.send(env=self.replies("Delivered.\n"))
        self.assertEqual(json.loads(self.t3_calls()[0]["argv"][8]), {"choice": "pick"})
        self.assertFalse(self.last()["has_reason"])

    def test_the_log_names_the_owners_assistant_and_t3_gets_the_full_message_id(self):
        spoken, typed = "message:mcp:client%3Amade-up-sign-in:thread-send:m1", "0f0f0f0f-0000-4000-8000-000000000001"
        for sent, logged in ((spoken, "message:mcp:client%3Aowner's assistant:thread-send:m1"), (typed, typed)):
            self.assertEqual(self.send("--owner-message", sent, env=self.replies("Delivered.")).returncode, 0)
            self.assertEqual(self.last()["owner_message"], logged)
            self.assertEqual(json.loads(self.t3_calls()[-1]["argv"][-1])["ownerMessage"], sent)
        self.assertNotIn("made-up-sign-in", self.log.read_text(encoding="utf-8"))

    def test_a_usage_error_exits_64_and_is_logged(self):
        r = self.run_cmd(ANSWER, ["send", "--run", "run-1"])
        self.assertEqual(r.returncode, 64)
        self.assertEqual(self.last()["outcome"], "usage-error")
        self.assertEqual(self.t3_calls(), [], "t3 is not called for a bad call")

    def test_t3_can_be_found_by_t3code_cli_path_or_on_path(self):
        env = {"DECISION_T3_BIN": None, "T3CODE_CLI_PATH": str(self.t3), "FAKE_REPLY": "[]"}
        self.assertEqual(self.run_cmd(ANSWER, ["list"], env=env, real=True).stdout.strip(), "Nothing is open.")
        env = {"DECISION_T3_BIN": None, "T3CODE_CLI_PATH": None, "PATH": str(self.tmp), "FAKE_REPLY": "[]"}
        self.assertEqual(self.run_cmd(ANSWER, ["list"], env=env, real=True).stdout.strip(), "Nothing is open.")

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
    def open(self, stdin=json.dumps(PAYLOAD), env=None, real=False):
        return self.run_cmd(OPEN, stdin=stdin, env=env, real=real)

    def test_the_envelope_and_the_flat_run_both_open_and_the_start_is_the_documented_command(self):
        envelope = json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}, "steps": []})
        r = self.open(env=self.replies(envelope), real=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Card open: run run-1."))
        argv = self.t3_calls()[0]["argv"]
        self.assertEqual(argv[:6], ["workflow", "start", "decision", "--key", "k1", "--json"])
        self.assertEqual(json.loads(argv[7]), PAYLOAD)
        r = self.open(env=self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})), real=True)
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"))

    def test_with_no_log_path_set_the_log_goes_under_the_state_dir(self):
        envelope = json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}, "steps": []})
        r = self.open(env={**self.replies(envelope), "DECISION_CLI_LOG": None})
        self.assertEqual(r.returncode, 0, r.stderr)
        default = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "decision-cli.jsonl"
        self.assertEqual(len(default.read_text(encoding="utf-8").splitlines()), 1)

    def refused_question(self, card, stdin=None):
        before = len(self.t3_calls())
        r = self.open(stdin=json.dumps(card) if stdin is None else stdin)
        self.assertEqual((r.returncode, len(self.t3_calls()) - before, self.last()["outcome"], self.last()["exit"]), (64, 0, "refused-question", 64), r.stderr)
        self.assertIn("decision-open --help", r.stderr)
        return r

    def test_a_card_with_no_recommendation_or_only_the_generic_one_is_refused_and_nothing_opens(self):
        without = {k: v for k, v in PAYLOAD.items() if k != "recommendation"}
        for card in (without, {**PAYLOAD, "recommendation": None}, {**PAYLOAD, "recommendation": "   "},
                     {**PAYLOAD, "recommendation": "Check the numbered lines and exclusions against the original request."}):
            with self.subTest(recommendation=card.get("recommendation", "missing")):
                r = self.refused_question(card)
                self.assertIn("the card has no recommendation", r.stderr)

    def test_a_first_sentence_of_120_characters_opens_and_121_is_refused_and_the_length_is_said(self):
        opened = self.replies(json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}))
        ok = "Merge " + "x" * 113 + "?"
        long = "Merge " + "x" * 114 + "?"
        self.assertEqual((len(ok), len(long)), (120, 121))
        r = self.open(json.dumps({**PAYLOAD, "decision": ok}), env=opened)
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"), r.stderr)
        r = self.refused_question({**PAYLOAD, "decision": long})
        self.assertIn('the first sentence of "decision" is 121 characters; the limit is 120', r.stderr)

    def test_only_the_first_sentence_of_decision_is_measured(self):
        opened = self.replies(json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}))
        second = "Background: " + "word " * 60 + "end."
        r = self.open(json.dumps({**PAYLOAD, "decision": "Merge PR 12? " + second}), env=opened)
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"), r.stderr)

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
                         {"workflow": "gate-park", "run": "run-g", "stage": "gate-park", "gate": "run-g:approve-plan",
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

    def test_a_failing_match_opens_the_card_and_writes_dup_check_error(self):
        env = self.match_stub("echo 'open-items broke' >&2; exit 1")
        r = self.open(env={**self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})), **env})
        self.assertEqual((r.returncode, len(self.t3_calls())), (0, 1), r.stderr)
        failed = next(row for row in self.workflow_rows() if row["outcome"] == "dup-check-error")
        self.assertEqual((failed["run"], failed["stage"], failed["item"]), (None, "decision-open", None))
        self.assertIn("open-items broke", failed["detail"])
        # the watchdog counts any outcome ending in -failed as a workflow failure; this row must not be one of them
        self.assertFalse(failed["outcome"].endswith("-failed"))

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

    def test_fix_choices(self):
        for given, want in (
            ({"label": "approve", "description": "go"}, {"value": "approve", "description": "go"}),
            ({"value": "hold", "label": "Hold it"}, {"value": "hold", "label": "Hold it"}),
            ({"value": " ", "label": "ok"}, {"value": "ok"}),
            ("no", "no"),
        ):
            with self.subTest(given=given):
                payload = {"choices": [given]}
                self.assertIsNone(OPEN_MODULE.fix_choices(payload))
                self.assertEqual(payload["choices"], [want])
        for bad in ({"description": "go"}, {"value": " "}, {"label": "***"}, "***", 3, None):
            with self.subTest(bad=bad):
                self.assertIn("choice 2 has no value", OPEN_MODULE.fix_choices({"choices": ["yes", bad]}))
        for none in ({}, {"choices": None}, {"choices": []}):
            self.assertIsNone(OPEN_MODULE.fix_choices(none), "whether there are choices at all is checked elsewhere")

    def test_the_command_starts_the_card_with_fixed_choices_and_refuses_one_with_no_value(self):
        ok = self.replies(json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}}))
        r = self.open(stdin=json.dumps(dict(PAYLOAD, choices=[{"label": "approve"}, "no"])), env=ok)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.t3_calls()[0]["argv"][7])["choices"], [{"value": "approve"}, "no"])
        r = self.open(stdin=json.dumps(dict(PAYLOAD, choices=["yes", {"description": "go"}])), env=ok)
        self.assertEqual(r.returncode, 64)
        self.assertIn("choice 2 has no value", r.stderr)
        self.assertEqual(len(self.t3_calls()), 1, "a refused card never reaches t3")

    def test_a_reply_thread_that_is_not_a_thread_id_is_refused_because_the_answer_would_be_lost(self):
        r = self.open(stdin=json.dumps(dict(PAYLOAD, replyThreadId="bad id")))
        self.assertEqual((r.returncode, self.t3_calls()), (64, []))
        self.assertIn("the answer would be lost", r.stderr)

    def test_the_log_line_has_the_key_and_status_but_no_card_text(self):
        self.open(env=self.replies(json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}})))
        rec = self.last()
        self.assertEqual((rec["cmd"], rec["action"], rec["key"], rec["run_id"], rec["t3_reply"], rec["outcome"], rec["exit"]),
                         ("decision-open", "open", "k1", "run-1", "waiting", "ok", 0))
        self.assertNotIn("Merge PR 12", self.log.read_text(encoding="utf-8"))


def decision_open():
    """The command as a module, to test its rules on their own."""
    loader = importlib.machinery.SourceFileLoader("decision_open", str(OPEN))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("decision_open", loader))
    loader.exec_module(module)
    return module


def needs_plan_record():
    return decision_open().needs_plan_record


class PlanRecordOnTheCard(Base):
    """A card that asks the owner to approve a plan comes with a plan record behind a shartifacts link. The real plan-record and shartifact-publish run against a scratch T3 store and local HTTP server."""
    PLAN = {**PAYLOAD, "decision": "Approve the plan?", "recommendation": "approve", "choices": ["approve", "reject"],
            "links": [{"label": "Plan", "url": "https://shartifacts.example.test/a/abc"}]}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.published = []
        cls.fail_publish = False

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if cls.fail_publish:
                    self.send_response(500)
                    self.end_headers()
                    return
                art_id = f"art-{len(cls.published) + 1}"
                cls.published.append({"id": art_id, **body})
                reply = json.dumps({"id": art_id}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args):
                pass

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.__class__.published.clear()
        self.__class__.fail_publish = False
        self.api_base = f"http://127.0.0.1:{self.__class__.port}"
        self.env["T3CODE_HOME"] = str(fx.store(self.tmp / "t3-home"))
        self.env["SHARTIFACT_API_URL"] = f"{self.api_base}/api/artifacts"
        self.env["SHARTIFACT_PUBLISH_LOG"] = str(self.tmp / "state/agent-harness/shartifact-publish.jsonl")
        self.env.pop("PLAN_RECORD_BIN", None)
        self.env.pop("SHARTIFACT_PUBLISH_BIN", None)

    def open(self, card, real=False, **fields):
        opened = self.replies(json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}))
        return self.run_cmd(OPEN, stdin=json.dumps({**card, **fields}), env=opened, real=real)

    def sent(self):
        call, = (call for call in self.t3_calls() if call["argv"][1] != "questions")
        return json.loads(call["argv"][call["argv"].index("--input") + 1])

    def refused(self, card, *said, **fields):
        """No card opens, and whatever the reason the message says both ways to pass."""
        said += ('"planRecord": "<path of the record>"', '"planRecord": "not a plan: <why>"')
        r = self.open(card, **fields)
        self.assertEqual((r.returncode, self.t3_calls()), (64, []), r.stderr)
        for text in said:
            self.assertIn(text, r.stderr)
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("refused-plan-record", 64))

    def checks(self):
        path = Path(self.env["XDG_STATE_HOME"]) / "agent-ops/plan-record.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_a_record_that_passes_opens_the_card_with_short_advice_and_a_link(self):
        r = self.open(self.PLAN, real=True, planRecord=str(fx.record(self.tmp / "plan")))
        self.assertEqual(r.returncode, 0, r.stderr)
        url = f"{self.api_base}/view/art-1"
        expected_hash = hashlib.sha256(fx.SUMMARY.encode("utf-8")).hexdigest()
        self.assertEqual(self.sent(), {**self.PLAN, "links": [*self.PLAN["links"], {"label": "Plan record", "url": url}], "planRecordHash": expected_hash},
                         "planRecord is not passed on and recommendation stays short")
        self.assertNotIn("Plan record:", self.sent()["recommendation"])
        self.assertEqual(len(self.published), 1)
        self.assertEqual((self.published[0]["title"], self.published[0]["kind"]), ("[UNVOUCHED] Plan record: k1", "markdown"))
        self.assertEqual(self.published[0]["content"], fx.SUMMARY.replace("\n- ", "\n\n- ", 1) + "\n")
        self.assertEqual(self.last()["plan_record_url"], url)
        check, = self.checks()
        self.assertEqual((check["outcome"], check["caller"]), ("ok", "decision-open:" + self.last()["id"]), "one id ties the card's row to the check's")

    def test_retrying_an_open_plan_card_skips_republish_and_refuses_an_older_record(self):
        first = str(fx.record(self.tmp / "first", messages={fx.MOVE: "in: first", fx.COLOUR: "out: Colours on the dashboard", fx.THANKS: "no ask: x"}))
        second = str(fx.record(self.tmp / "second", messages={fx.MOVE: "in: second", fx.COLOUR: "out: Colours on the dashboard", fx.THANKS: "no ask: x"}))
        dispatch = self.fake_t3(DISPATCH)
        env = {"DECISION_T3_BIN": str(dispatch), "FAKE_START": json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}), "FAKE_QUESTIONS": "[]"}
        r1 = self.run_cmd(OPEN, stdin=json.dumps({**self.PLAN, "planRecord": first}), env=env)
        self.assertEqual((r1.returncode, len(self.published)), (0, 1), r1.stderr)
        first_sent = self.sent()
        open_cards = json.dumps([{"runId": "run-1", "name": "decision", "request": {"title": "k1", "data": first_sent}}])
        # Same key and same plan record: no duplicate publish and no new plan_record_url logged.
        self.calls.unlink()
        r2 = self.run_cmd(OPEN, stdin=json.dumps({**self.PLAN, "planRecord": first}), env={**env, "FAKE_QUESTIONS": open_cards})
        self.assertEqual((r2.returncode, len(self.published)), (0, 1), r2.stderr)
        self.assertNotIn("plan_record_url", self.last())
        # Same key with a corrected plan record while the older card is open: refused, no publish, no start.
        self.calls.unlink()
        r3 = self.run_cmd(OPEN, stdin=json.dumps({**self.PLAN, "planRecord": second}), env={**env, "FAKE_QUESTIONS": open_cards})
        self.assertEqual((r3.returncode, len(self.published), self.last()["outcome"]), (64, 1, "refused-plan-record"), r3.stderr)
        self.assertIn("already shows an older plan record (run run-1)", r3.stderr)
        self.assertEqual([c["argv"][1] for c in self.t3_calls()], ["questions"])

    def test_a_failed_shartifact_publish_opens_no_card_and_logs_error(self):
        self.__class__.fail_publish = True
        r = self.open(self.PLAN, planRecord=str(fx.record(self.tmp / "plan")))
        self.assertEqual((r.returncode, self.starts()), (1, []), r.stderr)
        self.assertIn("could not publish the plan record to shartifacts", r.stderr)
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("cli-error", 1))
        self.assertIn("shartifact-publish failed", self.last()["error"])

    def test_a_record_that_fails_opens_no_card_and_names_the_fault(self):
        cases = {"no answer for owner message %s" % fx.MOVE: {"messages": {fx.COLOUR: "out: Colours on the dashboard", fx.THANKS: "no ask: x"}},
                 "deletes must be a list": {"deletes": None}, "leaves_out must be a list": {"leaves_out": None}, "does not show this deletes item: Another": {"deletes": ["Another"]}}
        for n, (fault, change) in enumerate(cases.items()):
            with self.subTest(fault=fault):
                self.refused(self.PLAN, fault, planRecord=str(fx.record(self.tmp / f"plan-{n}", **change)))
        self.refused(self.PLAN, "the record cannot be read", planRecord=str(self.tmp / "gone.json"))
        self.assertEqual(self.last()["plan_record"], str(self.tmp / "gone.json"))
        self.refused(self.PLAN, "the record cannot be read", planRecord="--caller")
        self.env["T3CODE_HOME"] = str(self.tmp / "nowhere")
        self.refused(self.PLAN, "no T3 store", planRecord=str(fx.record(self.tmp / "plan")))
        self.env["PLAN_RECORD_BIN"] = str(self.tmp / "missing")
        self.refused(self.PLAN, "does not pass", planRecord=str(fx.record(self.tmp / "plan")))

    def test_the_log_tells_a_missing_or_broken_checker_from_a_record_that_fails(self):
        record = str(fx.record(self.tmp / "plan", deletes=None))
        self.refused(self.PLAN, "deletes must be a list", planRecord=record)
        self.assertNotIn("error", self.last(), "the checker's own row holds the faults")
        self.env["PLAN_RECORD_BIN"] = str(self.tmp / "missing")
        self.refused(self.PLAN, "does not pass", planRecord=record)
        self.assertIn("plan-record gave no result: [Errno 2]", self.last()["error"])
        broken = self.tmp / "broken"
        broken.write_text("#!/usr/bin/env python3\nimport no_such_module\n", encoding="utf-8")
        broken.chmod(0o755)
        self.env["PLAN_RECORD_BIN"] = str(broken)
        self.refused(self.PLAN, "no_such_module", planRecord=record)
        self.assertEqual(self.last()["error"], "plan-record broke (exit 1): ModuleNotFoundError")

    def test_not_a_plan_opens_the_card_with_the_reason_on_it_and_in_the_log(self):
        r = self.open(self.PLAN, planRecord="not a plan: a report on last week")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.sent(), {**self.PLAN, "recommendation": "approve. (Not a plan, so it has no plan record: a report on last week)"})
        self.assertEqual(self.last()["plan_record"], "not a plan: a report on last week")
        self.assertEqual(self.checks(), [])

    def test_without_the_field_or_a_reason_no_card_opens_and_the_message_says_what_to_add(self):
        self.refused(self.PLAN)
        self.assertEqual(self.last()["plan_record"], "missing")
        for value in ("", "  ", "not a plan", "not a plan: ", 7):
            with self.subTest(value=value):
                self.refused(self.PLAN, planRecord=value)

    def test_which_cards_must_say_what_they_are_about(self):
        """The rule on its own, one trigger at a time: no other field of these cards could ask for a record."""
        needs = needs_plan_record()
        page = {"url": "https://shartifacts.example.test/a/abc"}
        for card in (*({"decision": "Should we %s the migration plan?" % words} for words in ("proceed with", "start", "begin", "build", "carry out", "run with", "move ahead with", "implement")),
                     {"decision": "Can we green-light the design?"}, {"decision": "Can we greenlight the design?"},
                     {"decision": "Is the plan good?", "choices": ["yes", "no"]}, {"decision": "New inbox design: ready?", "choices": [{"value": "a", "label": "Approve"}, "revise"]},
                     {"decision": "The migration plan is ready.", "choices": ["start_now", "wait"]},
                     {"decision": "Is the proposal good enough to approve?"}, {"decision": "Here is the roadmap. Sign off?"}, {"decision": "Blueprints: which one do we go with?"},
                     *({"recommendation": "%s the plan." % word} for word in ("Approve", "Sign off", "Accept", "Adopt", "Agree to", "Endorse", "Go ahead with", "Proceed with", "Confirm")),
                     {"choices": ["approve_plan"]}, {"choices": ["later", {"value": "a", "description": "Approve the design"}]},
                     {"choices": [{"id": "a", "label": "Approve"}], "links": [{**page, "label": "Plan and findings"}]}):
            with self.subTest(needs=card):
                self.assertTrue(needs(card))
        for card in ({"decision": "Merge PR 12? It is step 3 of the plan.", "choices": ["merge", "hold"]}, {"decision": "Is the plan good?", "choices": ["later", "never"]}, {"decision": "The signed-off plan has a typo. Fix it now or later?"}, {"decision": "Which design is on the page?"},
                     {}, {"decision": "Approve buying the disk?", "recommendation": "Approve.", "choices": ["approve"], "links": [{**page, "label": "Price comparison"}]},
                     {"decision": "Approve the wording of the design-principles rule?"}, {"decision": "The run stopped at explore-and-plan. Resume?"}, {"decision": "Is it planned?"},
                     {"recommendation": "Approve. The plan stays as it is."}, {"choices": ["merge"], "links": [{**page, "label": "Plan"}]}, {"choices": ["approve"], "links": [page, "x"]},
                     {"choices": [{"label": "later"}, {"value": None}]}, {"decision": None, "choices": None, "links": None}):
            with self.subTest(free=card):
                self.assertFalse(needs(card))

    def test_every_way_the_old_cards_asked_for_approval_of_a_plan_still_needs_a_record(self):
        """56 of 212 old cards asked for approval of a plan or design. Each row stands for the old cards that used these words: how many, and made-up text."""
        rows = ((28 + 4, "Approve the plan for the shop?"), (5, "Do you adopt this design? Your approval starts the work."), (2, "Approve the plan? Approval covers step 1."),
                (2, "Sign off the plan? One sign-off covers both pages."), (1, "Approve the plan and adopt its rules?"), (1, "The design and the plan are ready. Approve, so the build can start after sign-off?"),
                (1, "The design is ready. Approve it, and go ahead with the build?"), (1, "Approve the design?"), (1, "Sign off the plan and its design?"), (1, "Sign off, then build the design?"),
                (1, "Sign off and build? The design had its last sign-off round."), (1, "The design and plan wait for approval. Approve?"), (1, "Approve and implement the blueprint? Approval covers the design."),
                (1, "Plan and design: waive the last round, give approval and build?"), (1, "Give approval, waive the last round and build the plan? The waiver covers the design."), (1, "Accept the plan and design? To approve is a sign-off."))
        elsewhere = ((2, {"decision": "Approve? Your approval covers all three.", "recommendation": "Approve the plan."}),
                     (1, {"decision": "Approve?", "choices": ["approve"], "links": [{"label": "The plan", "url": "https://shartifacts.example.test/a/abc"}]}))
        self.assertEqual(sum(count for count, _ in rows + elsewhere), 56)
        for _, card in [(count, {"decision": question}) for count, question in rows] + list(elsewhere):
            with self.subTest(card=card):
                self.assertTrue(needs_plan_record()(card))

    def test_the_choice_words_do_not_matter_when_the_question_asks_for_a_plan(self):
        for choices in (["yes", "no"], [{"value": "start", "description": "Yes, start now"}, {"value": "revise"}], []):
            with self.subTest(choices=choices):
                self.refused({**PAYLOAD, "decision": "Start implementing this plan?", "recommendation": "Wait for the plan record.", "choices": choices, "links": []}, "planRecord")

    def test_a_checker_that_never_answers_opens_no_card(self):
        with tempfile.TemporaryDirectory() as folder:
            slow = Path(folder) / "slow"
            slow.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
            slow.chmod(0o755)
            code, out, err = decision_open().run_bin([str(slow)], "", 0.2)
        self.assertEqual((code, out, err), (None, "", "no answer after 0.2 seconds"))

    def test_other_cards_open_as_before(self):
        page = {"url": "https://shartifacts.example.test/a/abc"}
        for n, change in enumerate(({"decision": "Buy the disk?", "choices": ["approve", "reject"], "links": [{**page, "label": "Price comparison"}]},
                                    {"decision": "The report on last week is done. Is it good enough to close?", "choices": ["approve", "keep-open"], "links": [{**page, "label": "Report"}]},
                                    {"decision": "Approve the wording of the design-principles rule?", "choices": ["approve", "revise"], "links": [{**page, "label": "Rule"}]},
                                    {"decision": "Merge PR 12?", "choices": ["merge", "hold"], "links": [{**page, "label": "Plan"}]},
                                    {"choices": ["later"], "links": [page, "x"]})):
            with self.subTest(card=n):
                card = {**PAYLOAD, "recommendation": "Open it.", **change}
                r = self.open(card)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(self.t3_calls()[-1]["argv"][7]), card)
                self.assertNotIn("plan_record", self.last())

    def test_a_refused_duplicate_logs_the_recommendation_as_written_and_nothing_from_the_record(self):
        gate = self.tmp / "gate"
        gate.write_text("#!/bin/sh\necho '{\"gate\":\"r1:gate\",\"rule\":\"item\"}'\n", encoding="utf-8")
        gate.chmod(0o755)
        self.env["OPEN_ITEMS_BIN"] = str(gate)
        for given in (str(fx.record(self.tmp / "plan")), "not a plan: a report on last week"):
            with self.subTest(given=given):
                r = self.open(self.PLAN, planRecord=given)
                self.assertEqual((r.returncode, self.t3_calls()), (3, []), r.stderr)
                self.assertEqual(self.published, [], "a refused duplicate publishes no plan record")
                rows = [json.loads(line) for line in (Path(self.env["XDG_STATE_HOME"]) / "agent-ops/workflows.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual((rows[-1]["outcome"], rows[-1]["text"]), ("gate-recommended", "approve"))

    def test_a_plan_card_that_was_already_open_is_listed_and_answered_without_a_record(self):
        self.refused(self.PLAN)
        waiting = {"runId": "run-1", "name": "decision", "request": {"title": "k1", "data": {**self.PLAN, "choices": [{"value": "approve"}, {"value": "reject"}]}}}
        shown = self.run_cmd(ANSWER, ["list"], env=self.replies(json.dumps([waiting])))
        self.assertEqual((shown.returncode, "Approve the plan?" in shown.stdout), (0, True), shown.stderr)
        sent = self.run_cmd(ANSWER, ["send", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1", "--choice", "approve"], env=self.replies("Delivered.\n"))
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertEqual((self.last()["outcome"], self.t3_calls()[-1]["argv"][:4]), ("ok", ["workflow", "signal", "--run", "run-1"]))
        self.assertEqual(self.checks(), [])

    def test_a_purchase_that_reads_like_a_plan_opens_once_it_says_so(self):
        for decision in ("Approve buying the annual hosting plan?", "Buy the disk? It is in the server plan."):
            with self.subTest(decision=decision):
                self.calls.unlink(missing_ok=True)
                card = {**self.PLAN, "decision": decision}
                self.refused(card, '"not a plan: a purchase"')
                r = self.open(card, planRecord="not a plan: a purchase")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.sent()["recommendation"], "approve. (Not a plan, so it has no plan record: a purchase)")

    def request(self, design="design: reviewed plan-1", cards=(), ask=True, **fields):
        """Run `change intent --ask` (or without --ask) on a request in its own folder, while `cards` are open: (the finished command, the file, its text before)."""
        self.fake_t3(DISPATCH)
        path = self.tmp / "request" / "intent.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"repo": "octo/shop", "source": "message-1", "lines": ["1. Keep it small."], "exclusions": [], "plane": "Plane: SHOP-7", "design": design,
                                    "exceptions": [], "examples": ["You open the shop page and it loads in one screen."], "recommendation": self.ADVICE, **fields}), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        env = {**self.env, "FAKE_START": json.dumps({"runId": "card-1"}), "FAKE_QUESTIONS": json.dumps(list(cards)), "PATH": f"{self.tmp}{os.pathsep}{os.environ['PATH']}"}
        return subprocess.run(["node", str(CHANGE), "intent", str(path), *(["--ask"] if ask else [])], capture_output=True, text=True, env=env, timeout=120), path, before

    ADVICE = "Yes: one revert undoes it"
    OLD_ADVICE = "Check the numbered lines and exclusions against the original request."  # what every card said before a request had its own

    def starts(self):
        return [call["argv"] for call in self.t3_calls() if call["argv"][1] == "start"]

    def test_a_request_with_no_recommendation_opens_no_card_and_the_message_says_what_to_add(self):
        for given in (None, "", "  ", "Yes: it is small.\nOne revert undoes it.", 7):
            with self.subTest(given=given):
                r, path, before = self.request("design: skipped A revert undoes it.", recommendation=given)
                self.assertEqual((r.returncode, self.starts()), (1, []), r.stdout)
                self.assertIn('"recommendation": "Yes: the page gets shorter and one revert undoes it."', r.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_a_first_sentence_of_line_1_of_120_characters_opens_and_121_is_refused(self):
        for length, code, started in ((120, 0, 1), (121, 1, 0)):
            with self.subTest(length=length):
                self.calls.unlink(missing_ok=True)
                sentence = "Keep " + "x" * (length - 6) + "."
                r, _, _ = self.request("design: skipped A revert undoes it.", lines=["1. " + sentence + " " + "More words. " * 30, "2. " + "y" * 300])
                self.assertEqual((r.returncode, len(self.starts())), (code, started), r.stderr)
        self.assertIn("The first sentence of line 1 is 121 characters and the limit is 120.", r.stderr)

    def test_a_card_that_is_already_open_stays_usable_with_what_it_was_opened_with(self):
        """The same request text always gets the same card, so a card from before a request had its own recommendation is found again and nothing is refused."""
        for line in ("1. Keep it small.", "1. Keep " + "x" * 200 + "."):
            with self.subTest(line=line[:20]):
                draft = {"design": "design: skipped A revert undoes it.", "lines": [line], "recommendation": None}
                r, path, _ = self.request(ask=False, **draft)
                self.assertEqual((r.returncode, self.t3_calls()), (0, []), r.stderr)
                key = "land-intent-" + json.loads(path.read_text(encoding="utf-8"))["sha256"]
                r, path, _ = self.request(cards=[{"runId": "card-7", "request": {"data": {"key": key, "recommendation": self.OLD_ADVICE}}}], **draft)
                self.assertEqual((r.returncode, self.starts()), (0, []), r.stderr)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["card"], "card-7")
                self.calls.unlink()

    def test_a_request_with_a_reviewed_design_links_its_plan_record_on_the_card(self):
        record = fx.record(self.tmp / "plan")
        expected_hash = hashlib.sha256(fx.SUMMARY.encode("utf-8")).hexdigest()
        hashes = set()
        for n, given in enumerate((str(record), "../plan/record.json"), 1):
            with self.subTest(given=given):
                self.calls.unlink(missing_ok=True)
                r, path, _ = self.request(planRecord=given)
                self.assertEqual(r.returncode, 0, r.stderr)
                sent = self.sent()
                self.assertEqual(sent["recommendation"], self.ADVICE, "recommendation stays short")
                self.assertEqual(sent["links"], [{"label": "Plan record", "url": f"{self.api_base}/view/art-{n}"}])
                self.assertEqual(sent["planRecordHash"], expected_hash)
                self.assertNotIn("planRecord", sent["decision"], "the approved text is the request alone")
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((saved["card"], saved["planRecord"]), ("card-1", given))
                hashes.add(saved["sha256"])
        self.assertEqual(len(hashes), 1, "the record is not part of the hash, so approved requests keep theirs")
        self.assertEqual(len(self.published), 2)
        self.assertEqual(self.published[0]["content"], fx.SUMMARY.replace("\n- ", "\n\n- ", 1) + "\n")
        self.assertEqual([(c["outcome"], c["caller"].partition(":")[0]) for c in self.checks()], [("ok", "change-intent")] * 2)

    def test_a_request_with_a_reviewed_design_fails_closed_when_shartifact_publish_fails(self):
        self.__class__.fail_publish = True
        r, path, before = self.request(planRecord=str(fx.record(self.tmp / "plan")))
        self.assertEqual((r.returncode, self.starts()), (1, []), r.stdout)
        self.assertIn("Could not publish the plan record to shartifacts", r.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_a_request_with_a_reviewed_design_opens_no_card_without_a_record_that_passes(self):
        silent = str(fx.record(self.tmp / "silent", messages={fx.COLOUR: "out: Something private", fx.THANKS: "no ask: x"}))
        for given, said in (({}, "needs a plan record"), ({"planRecord": " "}, "needs a plan record"), ({"planRecord": "not a plan: a purchase"}, "the record cannot be read"),
                            ({"planRecord": "gone.json"}, "the record cannot be read"), ({"planRecord": silent}, "no answer for owner message " + fx.MOVE)):
            with self.subTest(given=given):
                r, path, before = self.request(**given)
                self.assertEqual((r.returncode, self.starts()), (1, []), r.stdout)
                self.assertIn(said, r.stderr)
                self.assertIn('Put "planRecord": "<path of the record>" in', r.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertIn("Something private", r.stderr)
        self.assertNotIn("Something private", (Path(self.env["XDG_STATE_HOME"]) / "coordinator/actions.jsonl").read_text(encoding="utf-8"))

    def test_a_corrected_record_is_refused_while_the_card_with_the_older_one_is_open(self):
        """T3 gives the same card for the same request text, so without this the lead would think the owner sees the corrected record."""
        first, second = (str(fx.record(self.tmp / where, messages={fx.MOVE: "in: " + where, fx.COLOUR: "out: Colours on the dashboard", fx.THANKS: "no ask: x"}))
                         for where in ("first", "second"))
        r, _, _ = self.request(planRecord=first)
        self.assertEqual(r.returncode, 0, r.stderr)
        other = {"runId": "card-0", "request": {"data": {"key": "land-intent-other", "recommendation": "x"}}}
        cards = [listed_card("card-9"), other, {"runId": "card-1", "request": {"data": self.sent()}}]
        self.calls.unlink()
        r, path, before = self.request(planRecord=second, cards=cards)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("shows an older plan record", r.stderr)
        self.assertIn("t3 workflow withdraw --run card-1 --wait decision", r.stderr)
        self.assertEqual([call["argv"][1] for call in self.t3_calls()], ["questions"], "no card is asked for")
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(len(self.published), 1, "refused re-check publishes nothing")
        first_summary = fx.SUMMARY.replace("in: the first line", "in: first").replace("no ask: a thank you", "no ask: x")
        legacy = {"runId": "card-1", "request": {"data": {"key": cards[2]["request"]["data"]["key"], "recommendation": self.OLD_ADVICE + " (" + first_summary + ")"}}}
        for name, again, cards_open, started, extra_pub in (("the first record", {"planRecord": first}, cards, 0, 0),
                                                            ("a legacy card with inline record", {"planRecord": first}, [legacy], 0, 0),
                                                            ("another line", {"planRecord": second, "lines": ["1. Keep it small and quick."]}, cards, 1, 1)):
            with self.subTest(name):
                self.calls.unlink()
                before_pub = len(self.published)
                r, _, _ = self.request(cards=cards_open, **again)
                self.assertEqual((r.returncode, len(self.starts()), len(self.published) - before_pub), (0, started, extra_pub), r.stderr)

    def test_a_request_with_a_skipped_design_opens_as_before(self):
        r, _, _ = self.request("design: skipped A revert undoes it.")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.sent()["recommendation"], self.checks()), (self.ADVICE, []))


class Logging(Base):
    def test_every_call_writes_one_line_with_an_id_and_the_fields(self):
        self.run_cmd(ANSWER, ["list"], env=self.replies("[]"))
        self.run_cmd(OPEN, stdin="not json")
        self.run_cmd(ANSWER, ["send", "--run", "run-1"])
        recs = self.records()
        self.assertEqual(len(recs), 3)
        self.assertEqual(len({r["id"] for r in recs}), 3, "one id per call")
        for rec in recs:
            self.assertTrue({"id", "ts", "cmd", "action", "key", "run_id", "wait", "signal_id", "choice", "has_reason", "t3_exit",
                             "t3_reply", "outcome", "exit", "duration_ms"} <= set(rec), rec)
        self.assertEqual([r["outcome"] for r in recs], ["empty", "usage-error", "usage-error"])


# gate-mover run B, step B5: decision-open leaves shared-item cards open and decision-close closes cards by item. A fake t3 that answers each subcommand
# from the environment, so one test can make the start, the list or a withdraw fail on its own.
DISPATCH = """argv = sys.argv[1:]
if argv[:2] == ["workflow", "start"]:
    sys.stdout.write(os.environ.get("FAKE_START", "{}"))
    sys.exit(int(os.environ.get("FAKE_START_EXIT", "0")))
if argv[:2] == ["workflow", "questions"]:
    sys.stdout.write(os.environ.get("FAKE_QUESTIONS", "[]"))
    sys.exit(int(os.environ.get("FAKE_QUESTIONS_EXIT", "0")))
if argv[:2] == ["workflow", "withdraw"]:
    sys.stderr.write(os.environ.get("FAKE_WITHDRAW_ERR", ""))
    sys.stdout.write("{}")
    sys.exit(int(os.environ.get("FAKE_WITHDRAW_EXIT", "0")))
sys.exit(9)
"""
CLOSE = REPO / "dot_local/bin/executable_decision-close"


def watchdog_failure(outcome):
    """The rule stewards.ts isWorkflowFailureOutcome applies to a workflows.jsonl outcome."""
    return outcome.endswith("-failed") or outcome.startswith("publish-failed") or outcome.startswith("refused-") or outcome == "threads-file-corrupt"


def open_card_payload(key, item=None):
    payload = {"key": key, "decision": "Merge PR 12?", "recommendation": "merge", "choices": ["yes", "no"]}
    if item is not None:
        payload["item"] = item
    return payload


def listed_card(run, item=None):
    data = {} if item is None else {"item": item}
    return {"runId": run, "name": "decision", "request": {"title": run, "data": data}}


class SupersedeBase(Base):
    def setUp(self):
        super().setUp()
        self.env["DECISION_T3_BIN"] = str(self.fake_t3(DISPATCH))
        self.env["FAKE_START"] = json.dumps({"id": "new-run", "status": "waiting"})
        self.cards = []

    def argv_calls(self):
        return [json.loads(line)["argv"] for line in self.calls.read_text(encoding="utf-8").splitlines()] if self.calls.exists() else []

    def workflow_rows(self):
        path = self.tmp / "state" / "agent-ops" / "workflows.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def subcommands(self):
        return [argv[:2] for argv in self.argv_calls()]

    def withdraws(self):
        return [argv for argv in self.argv_calls() if argv[:2] == ["workflow", "withdraw"]]

    def open_card(self, payload, extra=None, real=False):
        env = {"FAKE_QUESTIONS": json.dumps(self.cards), **(extra or {})}
        return self.run_cmd(OPEN, [], stdin=json.dumps(payload), env=env, real=real)


class Supersede(SupersedeBase):
    def test_a_card_with_no_item_or_a_blank_one_withdraws_nothing_and_lists_nothing(self):
        self.cards = [listed_card("a"), listed_card("b", item=""), listed_card("c", item="   ")]
        for payload in (open_card_payload("k9"), open_card_payload("k10", item="  ")):
            proc = self.open_card(payload)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.subcommands(), [["workflow", "start"], ["workflow", "start"]], "no list and no withdraw")
        self.assertEqual(self.workflow_rows(), [])

    def test_two_different_questions_on_one_item_both_stay_open(self):
        state = self.tmp / "open-cards.json"
        state.write_text("[]", encoding="utf-8")
        stateful = self.fake_t3(f"""
import pathlib
path = pathlib.Path({str(state)!r})
cards = json.loads(path.read_text(encoding="utf-8"))
argv = sys.argv[1:]
if argv[:2] == ["workflow", "start"]:
    payload = json.loads(argv[argv.index("--input") + 1])
    key = payload["key"]
    existing = next((c for c in cards if c["request"]["data"]["key"] == key), None)
    if existing:
        sys.stdout.write(json.dumps({{"id": existing["runId"], "status": "waiting"}}))
    else:
        run_id = f"run-{{len(cards) + 1}}"
        cards.append({{"runId": run_id, "name": "decision", "request": {{"title": key, "data": payload}}}})
        path.write_text(json.dumps(cards), encoding="utf-8")
        sys.stdout.write(json.dumps({{"id": run_id, "status": "waiting"}}))
    sys.exit(0)
if argv[:2] == ["workflow", "questions"]:
    sys.stdout.write(path.read_text(encoding="utf-8"))
    sys.exit(0)
if argv[:2] == ["workflow", "withdraw"]:
    run_id = argv[argv.index("--run") + 1]
    cards = [c for c in cards if c["runId"] != run_id]
    path.write_text(json.dumps(cards), encoding="utf-8")
    sys.stdout.write("{{}}")
    sys.exit(0)
sys.exit(9)
""")
        env = {"DECISION_T3_BIN": str(stateful)}
        p1 = self.open_card({**open_card_payload("q1-20261225-1", item="item-12"), "decision": "Keep the first rule?"}, env, real=True)
        p2 = self.open_card({**open_card_payload("q2-20261225-1", item="item-12"), "decision": "Drop the second check?"}, env, real=True)
        self.assertEqual((p1.returncode, p2.returncode), (0, 0), p1.stderr + p2.stderr)
        waiting = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual([(c["runId"], c["request"]["data"]["key"], c["request"]["data"]["item"]) for c in waiting],
                         [("run-1", "q1-20261225-1", "item-12"), ("run-2", "q2-20261225-1", "item-12")])
        self.assertEqual(self.withdraws(), [])
        self.assertEqual(self.workflow_rows(), [])

    def test_a_same_key_rerun_withdraws_nothing(self):
        self.cards = [listed_card("k2-run", item="pr-12")]
        proc = self.open_card(open_card_payload("k2", item="pr-12"), {"FAKE_START": json.dumps({"id": "k2-run", "status": "waiting"})})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.withdraws(), [])
        self.assertEqual(self.workflow_rows(), [])

    def test_a_failed_start_withdraws_nothing(self):
        self.cards = [listed_card("old-run", item="pr-12")]
        proc = self.open_card(open_card_payload("k2", item="pr-12"), {"FAKE_START_EXIT": "1", "FAKE_START": "boom"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.subcommands(), [["workflow", "start"]])

    def test_a_gate_refusal_withdraws_nothing(self):
        stub = self.tmp / "gate-stub"
        stub.write_text("#!/bin/sh\necho '{\"gate\":\"r1:gate\"}'\n", encoding="utf-8")
        stub.chmod(0o755)
        self.cards = [listed_card("old-run", item="pr-12")]
        proc = self.open_card(open_card_payload("k2", item="pr-12"), {"OPEN_ITEMS_BIN": str(stub)})
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(self.argv_calls(), [], "the refusal calls t3 not at all")


class Close(SupersedeBase):
    def close(self, args, extra=None, real=False):
        env = {"FAKE_QUESTIONS": json.dumps(self.cards), **(extra or {})}
        return self.run_cmd(CLOSE, args, env=env, real=real)

    def test_closes_each_open_card_with_the_item_after_trimming_and_writes_a_row_each(self):
        self.cards = [listed_card("a", item="pr-12"), listed_card("b", item=" pr-12 "), listed_card("c", item="pr-13"), listed_card("d")]
        proc = self.close(["pr-12", "--reason", "merged"], real=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.withdraws(), [
            ["workflow", "withdraw", "--run", "a", "--wait", "decision", "--reason", "merged", "--json"],
            ["workflow", "withdraw", "--run", "b", "--wait", "decision", "--reason", "merged", "--json"],
        ])
        rows = self.workflow_rows()
        self.assertEqual([(r["outcome"], r["card"]) for r in rows], [("card-closed", "a"), ("card-closed", "b")])
        for row in rows:
            self.assertTrue(row["id"] and isinstance(row["duration_ms"], int), row)

    def test_no_open_card_with_that_item_exits_4_and_withdraws_nothing(self):
        self.cards = [listed_card("c", item="pr-13"), listed_card("d")]
        proc = self.close(["pr-12", "--reason", "merged"])
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(self.withdraws(), [])
        self.assertEqual([r["outcome"] for r in self.workflow_rows()], ["card-close-none"])

    def test_cards_with_no_item_are_never_closed_by_a_blank_item_or_any_other_item(self):
        self.cards = [listed_card("a"), listed_card("b", item="")]
        self.assertEqual(self.close(["   ", "--reason", "x"]).returncode, 64)
        self.assertEqual(self.close(["pr-12", "--reason", "x"]).returncode, 4)
        self.assertEqual(self.withdraws(), [])

    def test_a_failed_withdraw_exits_1_and_the_row_names_the_card(self):
        self.cards = [listed_card("a", item="pr-12")]
        proc = self.close(["pr-12", "--reason", "merged"], {"FAKE_WITHDRAW_EXIT": "1", "FAKE_WITHDRAW_ERR": "no such run"})
        self.assertEqual(proc.returncode, 1)
        rows = self.workflow_rows()
        self.assertEqual([(r["outcome"], r["card"]) for r in rows], [("card-close-error", "a")])
        self.assertIn("no such run", rows[0]["detail"])

    def test_a_failed_list_exits_1_and_closes_nothing(self):
        self.cards = [listed_card("a", item="pr-12")]
        proc = self.close(["pr-12", "--reason", "merged"], {"FAKE_QUESTIONS_EXIT": "1", "FAKE_QUESTIONS": "boom"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.withdraws(), [])
        self.assertEqual([r["outcome"] for r in self.workflow_rows()], ["card-close-error"])

    def test_an_empty_item_or_a_missing_reason_is_a_usage_error_64_and_t3_is_not_called(self):
        self.cards = [listed_card("a", item="pr-12")]
        self.assertEqual(self.close(["  ", "--reason", "x"]).returncode, 64)
        self.assertEqual(self.close(["pr-12"]).returncode, 64)
        self.assertEqual(self.argv_calls(), [])
        self.assertEqual([r["outcome"] for r in self.workflow_rows()], ["card-close-usage", "card-close-usage"])

    def test_no_outcome_of_decision_close_is_one_the_watchdog_counts_as_a_failure(self):
        self.cards = [listed_card("a", item="pr-12")]
        self.close(["pr-12", "--reason", "merged"])
        self.close(["pr-12", "--reason", "merged"], {"FAKE_WITHDRAW_EXIT": "1"})
        self.close(["pr-12", "--reason", "merged"], {"FAKE_QUESTIONS_EXIT": "1"})
        self.close(["pr-13", "--reason", "merged"])
        self.close(["  ", "--reason", "merged"])
        outcomes = [r["outcome"] for r in self.workflow_rows()]
        self.assertGreaterEqual(len(outcomes), 5, outcomes)
        self.assertEqual([o for o in outcomes if watchdog_failure(o)], [], outcomes)


class DecisionCloseProfile(unittest.TestCase):
    def test_decision_close_is_personal_only_like_decision_open(self):
        sys.path.insert(0, str(REPO / "tests/profiles"))
        import test_coverage

        personal = test_coverage.managed("personal")
        work = test_coverage.managed("axon-work-computer")
        self.assertIn(".local/bin/decision-close", personal)
        self.assertNotIn(".local/bin/decision-close", work)


class WorkMacBoundary(unittest.TestCase):
    def test_the_two_commands_are_personal_only(self):
        sys.path.insert(0, str(REPO / "tests/profiles"))
        import test_coverage

        personal = test_coverage.managed("personal")
        work = test_coverage.managed("axon-work-computer")
        for path in (".local/bin/decision-answer", ".local/bin/decision-open"):
            self.assertIn(path, personal)
            self.assertNotIn(path, work)


if __name__ == "__main__":
    unittest.main()
