#!/usr/bin/env python3
"""Tests for `agent-check quiet`: the three-question ladder, the 400/1100 cut, scrub before cut, one log row per attempted thread, the batch stop after two errors in a row,
the missing-key case (also through the real binary), input errors and the 20-thread cap. The CLI runs through main() with a fake classifier in place of OpenRouterDecisionAdapter."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "dot_local/bin/executable_agent-check"
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

from agent_check.adapters import cli  # noqa: E402
from agent_check.domain.models import (  # noqa: E402
    QUIET_MAX_THREADS,
    QUIET_Q_DONE,
    QUIET_Q_HANDOFF,
    QUIET_Q_WAIT,
    QUIET_VERDICTS,
    DecisionVerdict,
    ManyVerdict,
)

SENTINEL_AGENT = "AGENTTEXT-7f3a"
SENTINEL_OWNER = "OWNERTEXT-91bc"


def thread(n=1, **over):
    t = {
        "threadId": f"thread-{n}", "messageId": f"msg%3A{n}", "step": 60, "title": f"Title {n}", "seat": "seat-lead", "quietMinutes": 65, "lastRun": "completed",
        "openPrs": [{"repo": "o/r", "number": 7, "watched": False}], "pendingAsk": False, "scheduledTask": False,
        "lastMessageFrom": "agent", "agentText": f"{SENTINEL_AGENT} holding until the capacity lead says go", "inboundFrom": "owner", "inboundText": f"{SENTINEL_OWNER} please wait",
    }
    t.update(over)
    return t


class FakeClassifier:
    """`answers` maps each question to a bool, or a callable (text) -> bool/Exception. `fail_on` is a set of thread titles whose every call raises."""
    api_key = "test-key"

    def __init__(self, done=False, wait=False, handoff=False, fail_titles=()):
        self.answers = {QUIET_Q_DONE: done, QUIET_Q_WAIT: wait, QUIET_Q_HANDOFF: handoff}
        self.fail_titles = set(fail_titles)
        self.calls = []
        self.batch_calls = []

    def classify(self, model, question, text):
        question = question.instructions
        self.calls.append((model, question, text))
        if any(f"title: {t}\n" in text for t in self.fail_titles):
            raise RuntimeError("boom with a secret sk-or-v1-abcdefghijklmnop")
        return DecisionVerdict(positive=self.answers[question], confidence=0.9 if self.answers[question] else 0.1, model=model, input_tokens=100, output_tokens=0, cost_usd=0.001)

    def classify_many(self, model, questions, text):
        instrs = [q.instructions for q in questions]
        self.batch_calls.append((model, instrs, text))
        if any(f"title: {t}\n" in text for t in self.fail_titles):
            raise RuntimeError("boom with a secret sk-or-v1-abcdefghijklmnop")
        scored = []
        for q in questions:
            self.calls.append((model, q.instructions, text))
            ans = self.answers[q.instructions]
            scored.append((q.id, 0.9 if ans else 0.1))
        return ManyVerdict(
            scores=tuple(s for _, s in scored),
            model=model,
            input_tokens=100,
            output_tokens=0,
            cost_usd=0.001,
            answers=tuple(scored),
            returned_model=model,
        )

    @property
    def questions(self):
        return [q for _, q, _ in self.calls]


class QuietCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        routing_file = self.root / "system1-routing.json"
        routing_file.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"), encoding="utf-8")
        env = {
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "T3CODE_THREAD_ID": "thread-caller",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, argv, stdin="", fake=None, raises=None):
        built = []

        def factory(**kw):
            built.append(kw)
            if raises:
                raise raises
            return fake

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "OpenRouterDecisionAdapter", side_effect=factory), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), built

    def quiet(self, threads, fake=None, raw=None, **kw):
        code, out, err, built = self.run_cli(["quiet"], raw if raw is not None else json.dumps({"threads": threads}), fake, **kw)
        return code, (json.loads(out) if out.strip() else None), err, built

    def rows(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []

    # --- the ladder -------------------------------------------------------------------------------------------------------------------------------

    def test_no_threads_is_no_work_and_never_asks_for_the_classifier(self):
        from agent_check.usecases.quiet import run_quiet

        def boom():
            raise AssertionError("the classifier must not be built for an empty batch")

        out = run_quiet(threads=(), model="liquid/d1.3-ultra-20261130", session=None, get_classifier=boom, log=mock.Mock(), now_utc=lambda: "t", now_ms=lambda: 0, new_id=lambda: "i")
        self.assertEqual(out, ([], []))

    def test_truth_table_every_row(self):
        table = [
            # done, wait, handoff -> verdict, questions asked
            (True, False, False, "done", 1),
            (True, True, True, "done", 1),
            (False, False, False, "unclear", 2),
            (False, False, True, "unclear", 2),
            (False, True, True, "handoff", 3),
            (False, True, False, "waiting", 3),
        ]
        for done, wait, handoff, verdict, asked in table:
            with self.subTest(mode="batched", done=done, wait=wait, handoff=handoff):
                fake = FakeClassifier(done, wait, handoff)
                code, out, _, _ = self.quiet([thread()], fake)
                self.assertEqual(code, 0)
                self.assertIn(verdict, QUIET_VERDICTS)
                self.assertEqual(out["verdicts"], [{"threadId": "thread-1", "messageId": "msg%3A1", "step": 60, "verdict": verdict}])
                self.assertEqual(out["errors"], [])
                self.assertEqual(len(fake.batch_calls), 1)
                self.assertEqual(fake.questions, [QUIET_Q_DONE, QUIET_Q_WAIT, QUIET_Q_HANDOFF])

        routing_path = self.root / "system1-routing.json"
        cfg = json.loads(routing_path.read_text(encoding="utf-8"))
        cfg["roles"]["quiet"]["batch_limit"] = 1
        routing_path.write_text(json.dumps(cfg), encoding="utf-8")
        for done, wait, handoff, verdict, asked in table:
            with self.subTest(mode="serial", done=done, wait=wait, handoff=handoff):
                fake = FakeClassifier(done, wait, handoff)
                code, out, _, _ = self.quiet([thread()], fake)
                self.assertEqual(code, 0)
                self.assertEqual(out["verdicts"], [{"threadId": "thread-1", "messageId": "msg%3A1", "step": 60, "verdict": verdict}])
                self.assertEqual(len(fake.batch_calls), asked)
                self.assertEqual(fake.questions, [QUIET_Q_DONE, QUIET_Q_WAIT, QUIET_Q_HANDOFF][:asked])

    def test_one_log_row_per_attempted_thread_with_no_text(self):
        fake = FakeClassifier(False, True, True)
        self.quiet([thread(1), thread(2)], fake)
        rows = self.rows()
        self.assertEqual([(r["action"], r["outcome"], r["session"]) for r in rows], [("quiet", "handoff", "thread-1"), ("quiet", "handoff", "thread-2")])
        self.assertEqual(rows[0]["input_tokens"], 100)
        blob = json.dumps(rows)
        for s in (SENTINEL_AGENT, SENTINEL_OWNER, "Title 1"):
            self.assertNotIn(s, blob)

    # --- what the model sees ----------------------------------------------------------------------------------------------------------------------

    def test_owner_and_agent_text_reach_the_classifier_and_nowhere_else(self):
        fake = FakeClassifier(True)
        code, out, err, _ = self.run_cli(["quiet"], json.dumps({"threads": [thread()]}), fake)
        text = fake.calls[0][2]
        self.assertIn(SENTINEL_AGENT, text)
        self.assertIn(SENTINEL_OWNER, text)
        self.assertIn("the human owner (Michael)", text)
        for s in (SENTINEL_AGENT, SENTINEL_OWNER):
            self.assertNotIn(s, out + err + json.dumps(self.rows()))

    def test_cut_is_first_400_and_last_1100_of_a_long_message(self):
        long = "A" * 400 + "M" * 3000 + "Z" * 1100
        fake = FakeClassifier(True)
        self.quiet([thread(agentText=long, inboundFrom="none", inboundText="")], fake)
        text = fake.calls[0][2]
        body = text.split("LAST MESSAGE WRITTEN BY THE THREAD'S AGENT:\n")[1]
        self.assertEqual(body, "A" * 400 + "\n[...]\n" + "Z" * 1100)
        self.assertNotIn("LAST MESSAGE SENT TO THE THREAD", text)

    def test_a_message_of_exactly_1500_is_not_cut(self):
        msg = "x" * 1500
        fake = FakeClassifier(True)
        self.quiet([thread(agentText=msg, inboundFrom="none", inboundText="")], fake)
        self.assertIn(msg, fake.calls[0][2])
        self.assertNotIn("[...]", fake.calls[0][2])

    def test_secrets_are_scrubbed_before_the_cut_and_in_the_title(self):
        secret = "sk-or-v1-" + "a1b2c3d4" * 8
        # the secret straddles the head/cut boundary: cutting first would leave half of it visible
        msg = "x" * 390 + secret + "y" * 3000
        fake = FakeClassifier(True)
        self.quiet([thread(agentText=msg, title="Fix " + secret, inboundText="token op://vault/item/field here")], fake)
        text = fake.calls[0][2]
        self.assertNotIn("sk-or-v1", text)
        self.assertNotIn("op://", text)
        self.assertIn("[REDACTED]", text)

    # --- failures ---------------------------------------------------------------------------------------------------------------------------------

    def test_a_failed_thread_writes_exactly_one_error_row_and_is_listed(self):
        fake = FakeClassifier(False, True, True, fail_titles=["Title 2"])
        code, out, _, _ = self.quiet([thread(1), thread(2), thread(3)], fake)
        self.assertEqual(code, 0)
        self.assertEqual([v["threadId"] for v in out["verdicts"]], ["thread-1", "thread-3"])
        self.assertEqual(out["errors"], [{"threadId": "thread-2", "messageId": "msg%3A2", "step": 60}])
        errs = [r for r in self.rows() if r["outcome"] == "error"]
        self.assertEqual(len(errs), 1)
        self.assertNotIn("sk-or-v1-abcdefghijklmnop", json.dumps(errs))

    def test_two_errors_in_a_row_stop_the_batch_and_the_rest_are_in_neither_list(self):
        fake = FakeClassifier(False, True, True, fail_titles=["Title 1", "Title 2"])
        code, out, _, _ = self.quiet([thread(1), thread(2), thread(3), thread(4)], fake)
        self.assertEqual(code, 0)
        self.assertEqual(out["verdicts"], [])
        self.assertEqual([e["threadId"] for e in out["errors"]], ["thread-1", "thread-2"])
        self.assertEqual(len(self.rows()), 2)

    def test_an_error_then_a_verdict_resets_the_run_of_errors(self):
        fake = FakeClassifier(True, fail_titles=["Title 1", "Title 3"])
        _, out, _, _ = self.quiet([thread(1), thread(2), thread(3), thread(4)], fake)
        self.assertEqual([v["threadId"] for v in out["verdicts"]], ["thread-2", "thread-4"])
        self.assertEqual([e["threadId"] for e in out["errors"]], ["thread-1", "thread-3"])

    def test_no_key_through_a_factory_that_raises_is_one_error_row_and_empty_lists(self):
        code, out, _, _ = self.quiet([thread(1), thread(2)], raises=RuntimeError("missing OPENROUTER_API_KEY"))
        self.assertEqual((code, out), (0, {"verdicts": [], "errors": []}))
        self.assertEqual([(r["action"], r["outcome"]) for r in self.rows()], [("quiet", "error")])

    def test_an_adapter_with_an_empty_key_counts_as_no_key(self):
        fake = FakeClassifier(True)
        fake.api_key = ""
        code, out, _, _ = self.quiet([thread(1), thread(2)], fake)
        self.assertEqual((code, out), (0, {"verdicts": [], "errors": []}))
        self.assertEqual(fake.calls, [])
        self.assertEqual(len(self.rows()), 1)

    # --- input ------------------------------------------------------------------------------------------------------------------------------------

    def test_bad_input_exits_2_and_echoes_nothing(self):
        bad = [
            ({"threads": [thread(title=5)]}, "threads[0].title"),
            ({"threads": [thread(1), thread(2, step="60")]}, "threads[1].step"),
            ({"threads": [thread(inboundFrom="agent")]}, "threads[0].inboundFrom"),
            ({"threads": [thread(lastMessageFrom="robot")]}, "threads[0].lastMessageFrom"),
            ({"threads": [thread(openPrs=[{"repo": "o/r"}])]}, "threads[0].openPrs[0]"),
            ({"nothreads": []}, "threads list"),
        ]
        for data, field in bad:
            with self.subTest(field=field):
                fake = FakeClassifier(True)
                code, out, err, _ = self.run_cli(["quiet"], json.dumps(data), fake)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(field, err)
                for s in (SENTINEL_AGENT, SENTINEL_OWNER):
                    self.assertNotIn(s, err)
                self.assertEqual(fake.calls, [])
        code, out, err, _ = self.run_cli(["quiet"], "not json " + SENTINEL_OWNER, FakeClassifier())
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn(SENTINEL_OWNER, err + json.dumps(self.rows()))

    def test_more_than_20_threads_exits_2(self):
        code, out, err, _ = self.run_cli(["quiet"], json.dumps({"threads": [thread(i) for i in range(QUIET_MAX_THREADS + 1)]}), FakeClassifier())
        self.assertEqual((code, out), (2, ""))
        code, out, _, _ = self.quiet([thread(i) for i in range(QUIET_MAX_THREADS)], FakeClassifier(True))
        self.assertEqual((code, len(out["verdicts"])), (0, QUIET_MAX_THREADS))

    def test_inbound_none_and_unknown_authors_are_accepted(self):
        for kw in ({"inboundFrom": "none", "inboundText": ""}, {"inboundFrom": "other-agent"}, {"inboundFrom": "unknown"}, {"lastMessageFrom": "unknown"}, {"lastMessageFrom": "other-agent"}):
            with self.subTest(kw=kw):
                code, out, _, _ = self.quiet([thread(**kw)], FakeClassifier(True))
                self.assertEqual((code, out["verdicts"][0]["verdict"]), (0, "done"))


class QuietBinaryTests(unittest.TestCase):
    """The real binary with no key and no network: the adapter's constructor does not raise, so the CLI must."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        routing_file = root / "system1-routing.json"
        routing_file.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.log = root / "state/agent-check.jsonl"
        self.env = {k: v for k, v in os.environ.items() if k != "OPENROUTER_API_KEY"}
        self.env.update(
            AGENT_OPS_STATE_DIR=str(root / "state"),
            AGENT_OPS_LOG=str(self.log),
            AGENT_HARNESS_GUARD_LOG=str(root / "state/guard.jsonl"),
            AGENT_CHECK_DISABLE_OP="1",
            AGENT_CHECK_ALLOW_TEST_LOOPBACK="1",
            AGENT_CHECK_ROUTING_FILE=str(routing_file),
            OPENROUTER_API_BASE="http://127.0.0.1:9/api/v1/systemone",
        )

    def test_no_key_two_threads_is_exit_0_empty_lists_and_exactly_one_error_row(self):
        r = subprocess.run([str(CLI), "quiet"], env=self.env, input=json.dumps({"threads": [thread(1), thread(2)]}), capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"verdicts": [], "errors": []})
        rows = [json.loads(x) for x in self.log.read_text().splitlines() if x.strip()]
        self.assertEqual([(x["action"], x["outcome"]) for x in rows], [("quiet", "error")])

    def test_bad_input_exits_2_with_empty_stdout(self):
        r = subprocess.run([str(CLI), "quiet"], env=self.env, input=json.dumps({"threads": [thread(title=1)]}), capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stdout), (2, ""))


if __name__ == "__main__":
    unittest.main()
