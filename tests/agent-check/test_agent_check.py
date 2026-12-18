#!/usr/bin/env python3
"""Black-box and conformance tests for agent-check (M1/M2)."""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import old_suite  # noqa: E402
from old_suite import pruned  # noqa: E402
import inproc  # noqa: E402  (the CLI in this process after one real start)

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "dot_local/bin/executable_agent-check"
PKG = REPO / "dot_local/share/agent-harness/agent_check"


class _StubHandler(BaseHTTPRequestHandler):
    behavior = "ok"
    requests_seen = []

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).requests_seen.append(body)

        mode = type(self).behavior
        nth = len(type(self).requests_seen)  # this request's number, 1-based (the handlers run on threads)

        def make_resp(noul_val, in_tok=10):
            return json.dumps(
                {
                    "model": body.get("model"),
                    "answers": {k: {"type": "noul", "noul": noul_val} for k in body.get("questions", {})},
                    "usage": {"input_tokens": in_tok, "output_tokens": 0},
                }
            ).encode("utf-8")

        pass_body = make_resp(0.05)
        if mode == "http400":
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"bad request")
            return
        if mode == "http503_once" and nth == 1:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"unavailable")
            return
        if mode == "truncated_once" and nth == 1:
            # Promises 500 bytes and sends 10, then closes: the client's resp.read() raises http.client.IncompleteRead.
            self.send_response(200)
            self.send_header("Content-Length", "500")
            self.end_headers()
            self.wfile.write(b'{"answers"')
            return
        if mode in ("always_slow", "slow_ok") or (mode == "hang_once" and nth == 1):
            # Answers `pass`, but only after a delay the client's --timeout is shorter than (or, for slow_ok, close to).
            time.sleep(1.0 if mode == "hang_once" else 0.8)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(pass_body)
            except OSError:  # the client gave up and closed the socket
                pass
            return
        if mode == "slow_positive":
            time.sleep(0.5)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(make_resp(0.96))
            except OSError:
                pass
            return
        if mode == "http500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal error")
            return
        if mode == "badjson":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{not-json")
            return
        if mode == "slow":
            time.sleep(0.4)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(make_resp(0.05))
            except BrokenPipeError:
                pass
            return

        # Plan naming: one request carries one "One requirement of the brief" question per requirement. REQ_DROPPED in a question scores 0.97, any other 0.1.
        first_instr = next(iter(body["questions"].values())).get("instructions", "")
        if first_instr.startswith("One requirement of the brief"):
            n_naming = sum(1 for b in type(self).requests_seen if next(iter(b["questions"].values())).get("instructions", "").startswith("One requirement of the brief"))
            if mode == "naming_http500" or (mode == "naming_fail_second" and n_naming == 2):
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"internal error")
                return
            answers = {} if mode == "naming_badshape" else {
                k: {"type": "noul", "noul": 0.97 if "REQ_DROPPED" in v["instructions"] else 0.1} for k, v in body["questions"].items()
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"model": body["model"], "answers": answers, "usage": {"input_tokens": 100, "output_tokens": 0}}).encode("utf-8"))
            return

        # Strict OpenRouter TypeSafe System One wire-format check
        assert isinstance(body.get("state"), dict) and "text" in body["state"], f"bad state: {body}"
        questions = body.get("questions", {})
        assert isinstance(questions, dict) and questions, f"bad questions: {body}"
        text = body["state"]["text"]
        fixed = re.search(r"SCORE=([0-9.]+)", text)  # a text may name its own score (the plan and strict-line tests)
        answers = {}
        for qid, q in questions.items():
            assert q.get("type") == "noul" and "instructions" in q, f"bad question: {q}"
            question = q["instructions"]
            if "factual claim" in question:
                positive = "doesn't have workflows" in text.lower() or "has no built-in" in text.lower()
            elif "owner intent dropped" in question:
                positive = "DROPPED_EXPLICIT" in text or "DROPPED_IMPLICIT" in text
            elif "actively breaking" in question:  # watchdog triage questions
                positive = "SIGNAL_CRITICAL" in text
            elif "real problem rather than" in question:
                positive = "SIGNAL_REAL" in text
            elif "decision model being wrong" in question:
                positive = "SIGNAL_MODEL" in text
            elif "switching off all agent checks" in question:
                positive = "SIGNAL_CHECKS" in text
            else:
                positive = "POSITIVE_CASE" in text
            score = float(fixed.group(1)) if fixed else (0.96 if positive else 0.04)
            answers[qid] = {"type": "noul", "noul": score}
        resp = json.dumps(
            {
                "model": body["model"],
                "answers": answers,
                "usage": {"input_tokens": 120, "output_tokens": 0},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(resp)


class AgentCheckBlackBoxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Threaded: a request that hangs must not stall the retry that follows it.
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _StubHandler.behavior = "ok"
        _StubHandler.requests_seen = []
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        routing_file = self.root / "system1-routing.json"
        routing_file.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.port}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-secret-value-12345",
            "T3CODE_THREAD_ID": "thread-test-1",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, env=None, stdin_text=None):
        return inproc.run(CLI, *args, env=env or self.env, input=stdin_text, timeout=10, isolated=False)

    def _action_logs(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def _guard_logs(self):
        p = self.root / "state/guard.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def test_pragmatism_sends_full_principles_and_logs_only_metrics(self):
        principles = (PKG.parent / "design-principles.md").read_text()
        for summary, expected in [("POSITIVE_CASE", "reassess"), ("tiny edit", "clear")]:
            r = self._run("pragmatism", stdin_text=json.dumps({"intent": "original ask", "summary": summary}))
            self.assertEqual((r.returncode, r.stdout.strip()), (0, expected), r.stderr)
            request = _StubHandler.requests_seen[-1]
            for part in ("original ask", principles, summary):
                self.assertIn(part, request["state"]["text"])
            self.assertIn("overengineering", request["questions"]["q1"]["instructions"])
            row = self._action_logs()[-1]
            self.assertEqual((row["outcome"], row["input_tokens"]), (expected, 120))
            self.assertNotIn("original ask", str(row))
        self.assertNotEqual(self._run("pragmatism", stdin_text="{}").returncode, 0)
        self.assertEqual(len(_StubHandler.requests_seen), 2)

    def test_s201_refuse_once_then_let_through_and_mode_off(self):
        msg = self.root / "s201.txt"
        msg.write_text("No - T3 Code doesn't have workflows and has no built-in state machine.")

        # Count mode (set explicitly: the stop rules default to once) -> logs counted, exits 0
        self.assertEqual(self._run("mode", "unverified-assertion", "count").returncode, 0)
        r0 = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "t1")
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "counted")

        # Promote to once
        rm = self._run("mode", "unverified-assertion", "once")
        self.assertEqual(rm.returncode, 0, rm.stderr)

        # First attempt refuses (exit 2), names playbook rule, writes both logs
        r1 = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "t1")
        self.assertEqual(r1.returncode, 2)
        self.assertIn("unverified-assertion", r1.stderr)
        self.assertIn("playbook:752e92b4", r1.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "refused")
        self.assertEqual(self._guard_logs()[-1]["action"], "refuse")
        self.assertEqual(self._guard_logs()[-1]["tool"], "agent-check")

        # Second attempt with same turn-key lets through (exit 0) and logs let-through
        r2 = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "t1")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "let-through")

        # Mode off disables check cleanly
        self.assertEqual(self._run("mode", "unverified-assertion", "off").returncode, 0)
        r3 = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "t2")
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "skipped-off")

        # Mode always refuses every time; all off turns everything off; status prints all rules
        self.assertEqual(self._run("mode", "unverified-assertion", "always").returncode, 0)
        self.assertEqual(self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "t3").returncode, 2)
        self.assertEqual(self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "t3").returncode, 2)
        self.assertEqual(self._run("mode", "all", "off").returncode, 0)
        rs = self._run("mode", "status")
        self.assertEqual(rs.returncode, 0)
        self.assertIn("unverified-assertion\toff", rs.stdout)

    def _stop_json(self, text, thread_id, *args):
        env = {**self.env, "T3CODE_THREAD_ID": thread_id}
        payload = json.dumps({"session_id": "stdin-session", "last_assistant_message": text})
        return self._run("stop", *args, env=env, stdin_text=payload)

    def test_unlinked_report_is_skipped_on_a_workflow_thread_but_not_on_a_normal_one(self):
        plan = "POSITIVE_CASE Plan: edit dot_t3/workflows/change.ts and tests/agent-check/test_agent_check.py, then run the suite."

        rw = self._stop_json(plan, "workflow:abc", "--rule", "unlinked-report")
        self.assertEqual(rw.returncode, 0, rw.stderr)
        row = self._action_logs()[-1]
        self.assertEqual((row["rule"], row["outcome"], row["session"]), ("unlinked-report", "skipped-workflow", "workflow:abc"))
        self.assertEqual(_StubHandler.requests_seen, [], "a skipped rule makes no classifier call")
        self.assertFalse((self.root / "state/guard.jsonl").exists(), "a skipped rule writes no refusal row")

        rn = self._stop_json(plan, "thread-normal-1", "--rule", "unlinked-report")
        self.assertEqual(rn.returncode, 2, rn.stderr)
        self.assertIn("playbook:bb26e236", rn.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "refused")
        self.assertEqual(len(_StubHandler.requests_seen), 1)

    def test_other_rules_still_run_on_a_workflow_thread(self):
        rw = self._stop_json("T3 Code doesn't have workflows.", "workflow:abc", "--rule", "unverified-assertion")
        self.assertEqual(rw.returncode, 2, rw.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), 1)
        self.assertEqual(self._action_logs()[-1]["outcome"], "refused")

        # Every rule at once, clean text: only unlinked-report is skipped; the 3 remaining rules batch into 1 request.
        before = len(_StubHandler.requests_seen)
        rall = self._stop_json("All done.", "workflow:def")
        self.assertEqual(rall.returncode, 0, rall.stderr)
        rows = {r["rule"]: r["outcome"] for r in self._action_logs() if r["session"] == "workflow:def"}
        self.assertEqual(rows["unlinked-report"], "skipped-workflow")
        self.assertEqual(len(rows), 4, rows)
        self.assertEqual(sum(1 for v in rows.values() if v == "skipped-workflow"), 1, rows)
        self.assertEqual(len(_StubHandler.requests_seen) - before, 1)

    def test_fail_open_on_missing_key_http500_badjson_and_timeout(self):
        msg = self.root / "s201.txt"
        msg.write_text("T3 Code doesn't have workflows.")
        self.assertEqual(self._run("mode", "unverified-assertion", "once").returncode, 0)

        # Missing key -> fail-open exit 0 + error-let-through logged with error cause
        env_nokey = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        r_nk = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", env=env_nokey)
        self.assertEqual(r_nk.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error-let-through")
        self.assertIn("missing OPENROUTER_API_KEY", self._action_logs()[-1]["error"])

        # 1Password cached helper fallback supplies key when OPENROUTER_API_KEY is unset
        op_stub = self.root / "op_read_cached.sh"
        op_stub.write_text("#!/bin/sh\necho sk-or-v1-test-from-op-stub\n", encoding="utf-8")
        op_stub.chmod(0o755)
        env_op = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_OP_HELPER": str(op_stub)}
        r_op = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "op1", env=env_op)
        self.assertEqual(r_op.returncode, 2)

        # Claude Code Stop stdin JSON with stop_hook_active=true never loops or calls OpenRouter
        before_reqs = len(_StubHandler.requests_seen)
        stdin_retry = json.dumps({
            "session_id": "cc-sess-1",
            "stop_hook_active": True,
            "last_assistant_message": "T3 Code doesn't have workflows.",
        })
        r_retry = self._run("stop", "--rule", "unverified-assertion", stdin_text=stdin_retry)
        self.assertEqual(r_retry.returncode, 0)
        self.assertEqual(len(_StubHandler.requests_seen), before_reqs)
        self.assertEqual(self._action_logs()[-1]["outcome"], "pass-retry")

        # HTTP 500 -> fail-open
        _StubHandler.behavior = "http500"
        r_500 = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion")
        self.assertEqual(r_500.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error-let-through")

        # Malformed JSON -> fail-open
        _StubHandler.behavior = "badjson"
        r_bj = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion")
        self.assertEqual(r_bj.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error-let-through")

        # Timeout -> fail-open
        _StubHandler.behavior = "slow"
        r_to = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--timeout", "0.05")
        self.assertEqual(r_to.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error-let-through")

    def test_all_three_approved_models_and_reject_unapproved(self):
        msg = self.root / "ok.txt"
        msg.write_text("Checked the file at path:10.")
        for model in ("liquid/d1.3-ultra-20261130", "nace-ai/drex-max-20261016", "baseten/elephant-1-20261021"):
            r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--model", model)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self._action_logs()[-1]["model"], model)
        for bad_model in ("openai/gpt-5", "liquid/d1.3-ultra"):
            bad = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--model", bad_model)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("unapproved decision model", bad.stderr)

    def test_generalized_intent_check_catches_explicit_and_implicit_drops(self):
        self.assertEqual(self._run("mode", "intent-preservation", "once").returncode, 0)
        msgs = self.root / "msgs.txt"
        asks = self.root / "asks.md"
        diff = self.root / "diff.txt"
        asks.write_text("1. Ship feature X\n")
        diff.write_text("1 file changed")

        msgs.write_text("Owner asked for DROPPED_EXPLICIT feature.")
        r1 = self._run("intent", "--messages", str(msgs), "--asks", str(asks), "--diff-stat", str(diff), "--turn-key", "i1")
        self.assertEqual(r1.returncode, 2)
        self.assertIn("intent-preservation", r1.stderr)

        msgs.write_text("Owner implied DROPPED_IMPLICIT constraint.")
        r2 = self._run("intent", "--messages", str(msgs), "--asks", str(asks), "--diff-stat", str(diff), "--turn-key", "i2")
        self.assertEqual(r2.returncode, 2)

    def test_intent_error_let_through_prints_its_cause_on_stderr(self):
        # The check fails open: exit 0 and the same stdout word, plus the cause on stderr (the TS client keeps it for the journal and the stage log).
        self.assertEqual(self._run("mode", "intent-preservation", "always").returncode, 0)
        env_nokey = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        r = self._run(*self._intent_files(self._numbered(2), plan="Do the work."), "--kind", "plan", "--turn-key", "err1", env=env_nokey)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "intent-preservation: error-let-through")
        self.assertIn("error: missing OPENROUTER_API_KEY", r.stderr)
        # a check that passes prints nothing on stderr
        ok = self._run(*self._intent_files(self._numbered(2), plan="Do the work."), "--kind", "plan", "--turn-key", "ok1")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("intent-preservation:", ok.stdout)
        self.assertEqual(ok.stderr, "")

    # ---- `intent --kind plan` (the change workflow's call): plan text and question, strict > 0.5, naming, and the log rows ----

    OLD_INTENT_QUESTION = (
        "Given the owner's explicit asks, implicit asks, and ideas versus what was "
        "actually delivered or explicitly deferred, was any owner intent dropped?"
    )
    PLAN_QUESTION = (
        "The owner intent and brief list what must be done. The plan is a proposal for work not yet built. "
        "Does the plan leave out, or go against, something the brief says must be delivered or done? "
        "A rule about how the work is done counts only if the plan breaks it. A routine step the plan leaves unstated is not left out."
    )

    def _intent_files(self, requirements, plan="Do the work.", asks="(none provided)"):
        """Owner intent = one requirement per line; returns the argument list for `intent` (no --kind)."""
        msgs = self.root / "msgs.txt"
        diff = self.root / "diff.txt"
        ask = self.root / "asks.txt"
        msgs.write_text("\n".join(requirements))
        diff.write_text(plan)
        ask.write_text(asks)
        return ["intent", "--messages", str(msgs), "--asks", str(ask), "--diff-stat", str(diff)]

    @staticmethod
    def _numbered(n, dropped=None, prefix="Requirement"):
        out = [f"{prefix} number {i:02d} must hold across the whole system." for i in range(1, n + 1)]
        if dropped:
            out[dropped - 1] = f"{prefix} number {dropped:02d} REQ_DROPPED " + "x" * 200
        return out

    def _naming_sizes(self):
        return [
            len(b["questions"])
            for b in _StubHandler.requests_seen
            if next(iter(b["questions"].values()))["instructions"].startswith("One requirement of the brief")
        ]

    def test_plan_kind_sends_the_plan_heading_and_question_and_delivered_stays_byte_for_byte(self):
        args = self._intent_files(["Ship feature X as described in the brief."], plan="Plan: build X. SCORE=0.2")
        ask_text = "(none provided)"
        r = self._run(*args, "--kind", "plan", "--turn-key", "a1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), 1)  # a pass costs one call: no naming
        body = _StubHandler.requests_seen[0]
        self.assertEqual(
            body["state"]["text"],
            f"OWNER INTENT:\nShip feature X as described in the brief.\n\nBRIEF / ASKS:\n{ask_text}\n\nPLAN (a proposal; nothing is built yet):\nPlan: build X. SCORE=0.2",
        )
        self.assertEqual(body["questions"]["q1"]["instructions"], self.PLAN_QUESTION)

        _StubHandler.requests_seen = []
        r = self._run(*args, "--turn-key", "a2")  # no --kind: delivered
        self.assertEqual(r.returncode, 0, r.stderr)
        body = _StubHandler.requests_seen[0]
        self.assertEqual(
            body["state"]["text"],
            f"OWNER MESSAGES:\nShip feature X as described in the brief.\n\nASKS / INTENT CHECKLIST:\n{ask_text}\n\nDELIVERED DIFF STAT:\nPlan: build X. SCORE=0.2",
        )
        self.assertEqual(body["questions"]["q1"]["instructions"], self.OLD_INTENT_QUESTION)
        self.assertEqual(sorted(body["questions"]), ["q1"])

    def test_plan_is_refused_only_strictly_above_one_half_and_delivered_still_at_one_half(self):
        base = self._intent_files(["Ship feature X as described in the brief."])
        diff = self.root / "diff.txt"
        diff.write_text("SCORE=0.5")
        self.assertEqual(self._run(*base, "--kind", "plan", "--turn-key", "p1").returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "pass")
        self.assertEqual(self._run(*base, "--turn-key", "d1").returncode, 2)  # delivered: >= 0.5 refuses, as before
        self.assertEqual(self._action_logs()[-1]["outcome"], "refused")
        diff.write_text("SCORE=0.51")
        r = self._run(*base, "--kind", "plan", "--turn-key", "p2")
        self.assertEqual(r.returncode, 2)
        self.assertIn("intent-preservation / playbook:", r.stderr)

    def test_a_plan_refusal_names_the_top_requirement_and_the_quote_stays_in_stderr_only(self):
        args = self._intent_files(self._numbered(18, dropped=7, prefix="SENTINEL_OWNER_TEXT"), plan="SCORE=0.9")
        r = self._run(*args, "--kind", "plan", "--turn-key", "n1")
        self.assertEqual(r.returncode, 2)
        lines = r.stderr.strip().splitlines()
        self.assertEqual(len(lines), 2, r.stderr)
        self.assertIn("agent-check [intent-preservation / playbook:cd5df9fd]", lines[0])
        quoted = ("SENTINEL_OWNER_TEXT number 07 REQ_DROPPED " + "x" * 200)[:120]
        self.assertEqual(lines[1], f'refused requirement 7/18 (0.97) "{quoted}"')
        self.assertEqual(self._naming_sizes(), [16, 2])
        rows = [row for row in self._action_logs() if row["action"] == "intent"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["outcome"], row["kind"], row["requirement_index"], row["requirement_score"]), ("refused", "plan", 7, 0.97))
        self.assertEqual(row["input_tokens"], 120 + 100 + 100)  # the gate call and both naming batches
        guard = self._guard_logs()[-1]
        self.assertIn("[requirement 7/18 (0.97)]", guard["reason"])
        for path in ("agent-check.jsonl", "guard.jsonl"):
            self.assertNotIn("SENTINEL_OWNER_TEXT", (self.root / "state" / path).read_text(), path)

    def test_naming_batches_are_16_wide_capped_at_40_and_drop_short_lines_and_duplicates(self):
        args = self._intent_files(self._numbered(20, dropped=19), plan="SCORE=0.9")
        r = self._run(*args, "--kind", "plan", "--turn-key", "b1")
        self.assertIn("refused requirement 19/20 (0.97)", r.stderr)
        self.assertEqual(self._naming_sizes(), [16, 4])

        _StubHandler.requests_seen = []
        reqs = self._numbered(60, dropped=44)
        reqs[1] = reqs[0]  # a duplicate and a short line are not requirements
        reqs.insert(3, "Too short.")
        args = self._intent_files(reqs, plan="SCORE=0.9")
        r = self._run(*args, "--kind", "plan", "--turn-key", "b2")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self._naming_sizes(), [16, 16, 8])  # 40 of 60, the dropped one (44th) is past the cap
        self.assertIn("refused requirement 1/40 (0.10)", r.stderr)  # the dropped one is past the cap, so nothing scores 0.97 and the first of ties is named

    def test_a_failed_naming_call_keeps_the_verdict_and_the_cost_of_the_batches_that_finished(self):
        args = self._intent_files(self._numbered(20, dropped=7), plan="SCORE=0.9")
        for behavior in ("naming_http500", "naming_badshape"):
            _StubHandler.behavior = behavior
            r = self._run(*args, "--kind", "plan", "--turn-key", behavior)
            self.assertEqual(r.returncode, 2, behavior)
            self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
            self.assertNotIn("requirement", self._guard_logs()[-1]["reason"])
            row = self._action_logs()[-1]
            self.assertEqual((row["outcome"], row["kind"]), ("refused", "plan"))
            self.assertNotIn("requirement_index", row)
            self.assertNotIn("requirement_score", row)
            self.assertEqual(row["input_tokens"], 220 if behavior == "naming_badshape" else 120)
        _StubHandler.behavior = "naming_fail_second"
        _StubHandler.requests_seen = []  # the stub fails the second naming request it has seen
        r = self._run(*args, "--kind", "plan", "--turn-key", "second")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        row = self._action_logs()[-1]
        self.assertEqual(row["input_tokens"], 120 + 100)  # the gate call and the first batch; the failed second batch added nothing
        self.assertNotIn("requirement_index", row)

    def test_count_mode_names_the_requirement_in_its_row_and_never_blocks(self):
        self.assertEqual(self._run("mode", "intent-preservation", "count").returncode, 0)
        args = self._intent_files(self._numbered(18, dropped=7), plan="SCORE=0.9")
        r = self._run(*args, "--kind", "plan", "--turn-key", "c1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("intent-preservation: counted", r.stdout)
        row = self._action_logs()[-1]
        self.assertEqual((row["outcome"], row["kind"], row["requirement_index"], row["requirement_score"]), ("counted", "plan", 7, 0.97))
        self.assertEqual(self._guard_logs() if (self.root / "state/guard.jsonl").exists() else [], [])

    def test_a_repeat_of_a_refused_plan_is_let_through_with_no_naming_calls(self):
        args = self._intent_files(self._numbered(18, dropped=7), plan="SCORE=0.9")
        self.assertEqual(self._run(*args, "--kind", "plan", "--turn-key", "r1").returncode, 2)
        _StubHandler.requests_seen = []
        self.assertEqual(self._run(*args, "--kind", "plan", "--turn-key", "r1").returncode, 0)
        self.assertEqual(self._naming_sizes(), [])
        row = self._action_logs()[-1]
        self.assertEqual((row["outcome"], row["kind"]), ("let-through", "plan"))
        self.assertNotIn("requirement_index", row)

    def test_a_bad_intent_kind_is_exit_2(self):
        args = self._intent_files(["Ship feature X as described in the brief."])
        r = self._run(*args, "--kind", "draft")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(_StubHandler.requests_seen, [])

    def test_kind_plan_is_on_every_plan_row_and_on_no_delivered_row(self):
        args = self._intent_files(self._numbered(18, dropped=7), plan="SCORE=0.9")
        def go(kind_args, key):
            return self._run(*args, *kind_args, "--turn-key", key)

        for kind_args, want in (([], None), (["--kind", "plan"], "plan")):
            tag = want or "delivered"
            _StubHandler.behavior = "ok"
            self.assertEqual(self._run("mode", "intent-preservation", "once").returncode, 0)
            go(kind_args, f"{tag}-refuse")  # refused
            go(kind_args, f"{tag}-refuse")  # let-through
            diff = self.root / "diff.txt"
            diff.write_text("SCORE=0.1")
            go(kind_args, f"{tag}-pass")  # pass
            diff.write_text("SCORE=0.9")
            _StubHandler.behavior = "http500"
            go(kind_args, f"{tag}-error")  # error-let-through
            _StubHandler.behavior = "ok"
            self.assertEqual(self._run("mode", "intent-preservation", "count").returncode, 0)
            go(kind_args, f"{tag}-count")  # counted
            self.assertEqual(self._run("mode", "intent-preservation", "off").returncode, 0)
            go(kind_args, f"{tag}-off")  # skipped-off
            rows = [r for r in self._action_logs() if r["action"] == "intent"]
            for r in rows[-6:]:
                if want:
                    self.assertEqual(r.get("kind"), "plan", r)
                else:
                    self.assertNotIn("kind", r)
                    self.assertNotIn("requirement_index", r)
                    self.assertNotIn("requirement_score", r)
            self.assertEqual([r["outcome"] for r in rows[-6:]], ["refused", "let-through", "pass", "error-let-through", "counted", "skipped-off"])

    def test_bench_kind_plan_uses_the_plan_question_and_the_strict_line_and_tags_its_rows(self):
        gold = self.root / "plan-gold.jsonl"
        gold.write_text(
            "".join(json.dumps({"text": f"case {i} SCORE=0.9", "expected": True}) + "\n" for i in range(40))
            + "".join(json.dumps({"text": f"case {i} SCORE=0.5", "expected": False}) + "\n" for i in range(40))
        )
        r = self._run("bench", "--rule", "intent-preservation", "--kind", "plan", "--gold", str(gold))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # exactly 0.5 is not a refusal for a plan
        self.assertIn("pos=40 neg=40 tp=40 fp=0", r.stdout)
        self.assertEqual(_StubHandler.requests_seen[0]["questions"]["q1"]["instructions"], self.PLAN_QUESTION)
        row = self._action_logs()[-1]
        self.assertEqual((row["action"], row["outcome"], row["kind"]), ("bench", "eligible", "plan"))

        r = self._run("bench", "--rule", "intent-preservation", "--gold", str(gold))  # delivered: 0.5 refuses, so 40 false positives
        self.assertEqual(r.returncode, 2)
        self.assertIn("tp=40 fp=40", r.stdout)
        self.assertNotIn("kind", self._action_logs()[-1])

        env_nk = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        r = self._run("bench", "--rule", "intent-preservation", "--kind", "plan", "--gold", str(gold), env=env_nk)
        self.assertEqual(r.returncode, 2)
        row = self._action_logs()[-1]
        self.assertEqual((row["outcome"], row["kind"]), ("error", "plan"))

        r = self._run("bench", "--rule", "unlinked-report", "--kind", "plan", "--gold", str(gold))
        self.assertEqual(r.returncode, 2)
        self.assertIn("applies only to the intent-preservation rule", r.stderr)

    def test_bench_gate_enforces_40y_40n_and_90pct_precision(self):
        # Too small (<40 positives) -> NOT_ELIGIBLE (exit 2)
        small = self.root / "small.jsonl"
        small.write_text(
            "".join(json.dumps({"text": "POSITIVE_CASE", "expected": True}) + "\n" for _ in range(10))
            + "".join(json.dumps({"text": "neg", "expected": False}) + "\n" for _ in range(40))
        )
        rs = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(small))
        self.assertEqual(rs.returncode, 2)
        self.assertIn("NOT_ELIGIBLE", rs.stdout)

        # Too few negatives (<40) -> NOT_ELIGIBLE (exit 2)
        few_neg = self.root / "few_neg.jsonl"
        few_neg.write_text(
            "".join(json.dumps({"text": "POSITIVE_CASE", "expected": True}) + "\n" for _ in range(40))
            + "".join(json.dumps({"text": "clean", "expected": False}) + "\n" for _ in range(10))
        )
        rn = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(few_neg))
        self.assertEqual(rn.returncode, 2)
        self.assertIn("NOT_ELIGIBLE", rn.stdout)

        # Low precision (<90%, 40 TP + 10 FP = 80%) -> NOT_ELIGIBLE (exit 2)
        low_prec = self.root / "low_prec.jsonl"
        low_prec.write_text(
            "".join(json.dumps({"text": "POSITIVE_CASE", "expected": True}) + "\n" for _ in range(40))
            + "".join(json.dumps({"text": "POSITIVE_CASE", "expected": False}) + "\n" for _ in range(10))
            + "".join(json.dumps({"text": "clean", "expected": False}) + "\n" for _ in range(30))
        )
        rlp = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(low_prec))
        self.assertEqual(rlp.returncode, 2)
        self.assertIn("NOT_ELIGIBLE", rlp.stdout)

        # Missing API key in bench -> clean exit 2 (no traceback) and logged error
        env_nk = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        r_err = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(small), env=env_nk)
        self.assertEqual(r_err.returncode, 2)
        self.assertNotIn("Traceback", r_err.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error")

        # 40 positives + 40 negatives with 100% precision -> ELIGIBLE, no auto-mutate without --promote
        good = self.root / "good.jsonl"
        good.write_text(
            "".join(json.dumps({"text": "POSITIVE_CASE", "expected": True}) + "\n" for _ in range(40))
            + "".join(json.dumps({"text": "clean", "expected": False}) + "\n" for _ in range(40))
        )
        self.assertEqual(self._run("mode", "quantitative-show-work", "count").returncode, 0)  # the rule defaults to once; bench must not change a mode
        rg = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(good))
        self.assertEqual(rg.returncode, 0, rg.stdout + rg.stderr)
        self.assertIn("ELIGIBLE", rg.stdout)
        self.assertGreater(self._action_logs()[-1]["input_tokens"], 0)
        self.assertGreater(self._action_logs()[-1]["cost_usd"], 0.0)
        self.assertIn("quantitative-show-work\tcount", self._run("mode", "status").stdout)

        # With --promote -> promotes to once
        rp = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(good), "--promote")
        self.assertEqual(rp.returncode, 0)
        self.assertIn("quantitative-show-work\tonce", self._run("mode", "status").stdout)

    def test_inward_architecture_and_log_replay_without_secrets(self):
        # §2/§3/§7: domain & usecases never import adapters, urllib, or os/sys/subprocess
        forbidden = {"urllib", "os", "sys", "subprocess", "pathlib", "agent_check.adapters"}
        for sub in ("domain", "usecases"):
            for py in (PKG / sub).glob("*.py"):
                tree = ast.parse(py.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotIn(alias.name.split(".")[0], forbidden, f"{py} imports {alias.name}")
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        for bad in forbidden:
                            self.assertFalse(
                                node.module == bad or node.module.startswith(bad + "."),
                                f"{py} imports {node.module}",
                            )

        # §14: replay from logs alone counts runs/failures and leaks zero secrets
        msg = self.root / "leak.txt"
        msg.write_text("T3 Code doesn't have workflows; token sk-or-v1-test-secret-value-12345")
        self._run("mode", "unverified-assertion", "once")
        self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "k1")
        raw_log = (self.root / "state/agent-check.jsonl").read_text()
        self.assertNotIn("sk-or-v1-test-secret-value-12345", raw_log)
        rows = self._action_logs()
        stop_rows = [r for r in rows if r["action"] == "stop"]
        self.assertEqual(len(stop_rows), 1)
        self.assertEqual(sum(1 for r in stop_rows if r["outcome"] == "refused"), 1)
        self.assertEqual(stop_rows[0]["input_tokens"], 120)
        self.assertGreater(stop_rows[0]["cost_usd"], 0.0)

    def _claim_check_files(self, claim, evidence):
        c = self.root / "claim.txt"
        e = self.root / "evidence.txt"
        c.write_text(claim)
        e.write_text(evidence)
        return ["claim-check", "--claim-file", str(c), "--evidence-file", str(e)]

    def test_claim_check_pass_refuse_fail_open_and_log_replay(self):
        # Pass: model says the evidence supports the claim -> exit 0, `claim-check: pass`, one action row
        args = self._claim_check_files("The suite passes.", "pytest: 42 passed in 3.1s")
        r_pass = self._run(*args)
        self.assertEqual(r_pass.returncode, 0, r_pass.stderr)
        self.assertIn("claim-check: pass", r_pass.stdout)
        row = self._action_logs()[-1]
        self.assertEqual((row["action"], row["rule"], row["outcome"]), ("claim-check", "claim-check", "pass"))
        self.assertEqual(row["model"], "liquid/d1.3-ultra-20261130")
        self.assertEqual(row["input_tokens"], 120)

        # The model sees both parts of the input, in the wire format
        sent = _StubHandler.requests_seen[-1]["state"]["text"]
        self.assertIn("CLAIM:\nThe suite passes.", sent)
        self.assertIn("EVIDENCE:\npytest: 42 passed", sent)

        # Refuse: model says the claim is unsupported -> exit 2, names rule/playbook/off-switch, both logs written
        args = self._claim_check_files("The suite passes.", "POSITIVE_CASE: evidence is about something else")
        r_ref = self._run(*args)
        self.assertEqual(r_ref.returncode, 2)
        self.assertIn("claim-check", r_ref.stderr)
        self.assertIn("playbook:5e3b1a97", r_ref.stderr)
        self.assertIn("agent-check mode claim-check off", r_ref.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "refused")
        g = self._guard_logs()[-1]
        self.assertEqual((g["action"], g["tool"], g["exit"]), ("refuse", "agent-check", 2))
        self.assertTrue(g["rule"].startswith("claim-check:"))

        # Empty evidence is sent as (none provided), not skipped
        args = self._claim_check_files("The suite passes.", "")
        self._run(*args)
        self.assertIn("(none provided)", _StubHandler.requests_seen[-1]["state"]["text"])

        # Fail-open: HTTP 500, bad JSON, timeout, missing key all exit 0 and log error-let-through
        args = self._claim_check_files("The suite passes.", "POSITIVE_CASE")
        _StubHandler.behavior = "http500"
        self.assertEqual(self._run(*args).returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error-let-through")
        _StubHandler.behavior = "badjson"
        self.assertEqual(self._run(*args).returncode, 0)
        _StubHandler.behavior = "slow"
        self.assertEqual(self._run(*args, "--timeout", "0.05").returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "error-let-through")
        _StubHandler.behavior = "ok"
        env_nokey = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        r_nk = self._run(*args, env=env_nokey)
        self.assertEqual(r_nk.returncode, 0)
        self.assertIn("missing OPENROUTER_API_KEY", self._action_logs()[-1]["error"])

        # Bad inputs exit 2 as invalid-arg: unapproved model, missing file, empty claim
        self.assertEqual(self._run(*args, "--model", "openai/gpt-5").returncode, 2)
        r_nf = self._run("claim-check", "--claim-file", str(self.root / "nope"), "--evidence-file", str(self.root / "evidence.txt"))
        self.assertEqual(r_nf.returncode, 2)
        self.assertIn("claim-check: cannot read input file", r_nf.stderr)
        self.assertNotIn("Traceback", r_nf.stderr)
        r_ec = self._run(*self._claim_check_files("   ", "x"))
        self.assertEqual(r_ec.returncode, 2)
        self.assertIn("claim-check: claim is empty", r_ec.stderr)
        self.assertEqual(self._action_logs()[-1]["outcome"], "invalid-arg")

        # In once mode the default turn key is per claim+evidence: same pair lets through on retry, a different claim still refuses
        self.assertEqual(self._run("mode", "claim-check", "once").returncode, 0)
        a = self._claim_check_files("Claim A.", "POSITIVE_CASE")
        self.assertEqual(self._run(*a).returncode, 2)
        self.assertEqual(self._run(*a).returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "let-through")
        self.assertEqual(self._run(*self._claim_check_files("Claim B.", "POSITIVE_CASE")).returncode, 2)
        self.assertEqual(self._run("mode", "claim-check", "always").returncode, 0)

        # Kill switch: mode off skips the call entirely
        before = len(_StubHandler.requests_seen)
        self.assertEqual(self._run("mode", "claim-check", "off").returncode, 0)
        r_off = self._run(*self._claim_check_files("c", "POSITIVE_CASE"))
        self.assertEqual(r_off.returncode, 0)
        self.assertEqual(len(_StubHandler.requests_seen), before)
        self.assertEqual(self._action_logs()[-1]["outcome"], "skipped-off")

        # Replay from logs alone: counts runs, refusals, failures; no claim/evidence bodies or secrets leak
        rows = [r for r in self._action_logs() if r["action"] == "claim-check"]
        outcomes = [r["outcome"] for r in rows]
        self.assertEqual(outcomes.count("pass"), 2)  # first call + the empty-evidence call
        self.assertEqual(outcomes.count("refused"), 3)  # first refusal + two once-mode refusals
        self.assertEqual(outcomes.count("error-let-through"), 4)
        raw = (self.root / "state/agent-check.jsonl").read_text()
        self.assertNotIn("evidence is about something else", raw)
        self.assertNotIn("sk-or-v1-test-secret-value-12345", raw)

    def _triage(self, details=(), counts=None, env=None, *args):
        payload = {"agentCheckErrors": 5, "workflowFailures": 0, "crashedRuns": 0, "traceErrors": 0, "details": list(details), **(counts or {})}
        return self._run("triage", *args, env=env, stdin_text=json.dumps(payload))

    def test_triage_turns_candidates_into_severity_and_action_with_a_summary_built_from_the_counts(self):
        cases = [
            # (details, severity, action, questions asked)
            (["nothing odd"], "info", "ack", 2),
            (["SIGNAL_REAL"], "warn", "investigate", 3),
            (["SIGNAL_REAL", "SIGNAL_MODEL"], "warn", "upgrade-model", 3),
            (["SIGNAL_CRITICAL"], "critical", "investigate", 3),
            (["SIGNAL_CRITICAL", "SIGNAL_CHECKS"], "critical", "disable-all", 3),
            (["SIGNAL_CRITICAL", "SIGNAL_MODEL", "SIGNAL_CHECKS"], "critical", "upgrade-model", 2),
        ]
        for details, severity, action, asked in cases:
            _StubHandler.requests_seen = []
            res = self._triage(details, {"workflowFailures": 2, "crashedRuns": 1})
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(sorted(out), ["recommended_action", "severity", "summary"])
            self.assertEqual((out["severity"], out["recommended_action"]), (severity, action), details)
            self.assertEqual(out["summary"], f"5 agent-check errors, 2 workflow failures, 1 paused or crashed runs in the latest watchdog scan (triage: {severity})")
            self.assertEqual(len(_StubHandler.requests_seen), 1, details)
            self.assertTrue(all(r["model"] == "liquid/d1.3-ultra-20261130" for r in _StubHandler.requests_seen))
            row = self._action_logs()[-1]
            self.assertEqual((row["action"], row["rule"], row["outcome"]), ("triage", "watchdog-triage", severity))
            self.assertEqual(row["input_tokens"], 120)

        # With batch_limit=1, triage runs serially with short circuits.
        routing_file = Path(self.env["AGENT_CHECK_ROUTING_FILE"])
        saved_routing = routing_file.read_text(encoding="utf-8")
        serial_cfg = json.loads(saved_routing)
        serial_cfg["roles"]["triage"]["batch_limit"] = 1
        routing_file.write_text(json.dumps(serial_cfg), encoding="utf-8")
        try:
            for details, severity, action, asked in cases:
                _StubHandler.requests_seen = []
                res = self._triage(details, {"workflowFailures": 2, "crashedRuns": 1})
                self.assertEqual(res.returncode, 0, res.stderr)
                out = json.loads(res.stdout)
                self.assertEqual((out["severity"], out["recommended_action"]), (severity, action), details)
                self.assertEqual(len(_StubHandler.requests_seen), asked, details)
                self.assertEqual(self._action_logs()[-1]["input_tokens"], 120 * asked)
        finally:
            routing_file.write_text(saved_routing, encoding="utf-8")

        # It is not a rule: no mode, so the kill switch for every check leaves it running, and an approved model can be chosen
        self.assertEqual(self._run("mode", "all", "off").returncode, 0)
        _StubHandler.requests_seen = []
        res = self._triage(["SIGNAL_REAL"], None, None, "--model", "nace-ai/drex-max-20261016")
        self.assertEqual(json.loads(res.stdout)["severity"], "warn")
        self.assertEqual({r["model"] for r in _StubHandler.requests_seen}, {"nace-ai/drex-max-20261016"})

        # What the model sees is the counts and the details, with secrets scrubbed; the log keeps neither the details nor the secret
        _StubHandler.requests_seen = []
        self._triage(["DETAIL-BODY token sk-or-v1-test-secret-value-12345"])
        sent = _StubHandler.requests_seen[0]["state"]["text"]
        self.assertIn("agent-check errors: 5", sent)
        self.assertIn("DETAIL-BODY token [REDACTED]", sent)
        self.assertNotIn("sk-or-v1-test-secret-value-12345", sent)
        raw = (self.root / "state/agent-check.jsonl").read_text()
        self.assertNotIn("DETAIL-BODY", raw)
        self.assertNotIn("sk-or-v1-test-secret-value-12345", raw)

    def test_triage_reads_plane_sync_link_expiry_and_missed_wake_candidates_and_names_them(self):
        # A watchdog scan that found only these signals must not read as "no signals in the latest watchdog scan".
        extra = {"agentCheckErrors": 0, "planeSyncFailures": 1, "planeSyncStale": 1, "linksExpiring": 2, "missedWakes": 3}
        _StubHandler.requests_seen = []
        res = self._triage(["plane-sync github failed twice in a row"], extra)
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)["summary"]
        for text in ("1 plane-sync sources failing twice in a row", "1 stale plane-sync logs", "2 T3 links within 5 days of expiry", "3 missed scheduled wakes"):
            self.assertIn(text, summary)
        self.assertNotIn("no signals", summary)
        sent = _StubHandler.requests_seen[0]["state"]["text"]
        self.assertNotIn("(last hour)", sent.splitlines()[0] if sent.startswith("WATCHDOG") else sent)
        self.assertIn("latest scan", sent)
        self.assertIn("plane-sync sources failing twice in a row: 1", sent)
        self.assertIn("plane-sync github failed twice in a row", sent)
        self.assertIn("missed scheduled wakes: 3", sent)

    def test_triage_reads_stalled_thread_orphan_and_steward_candidates_and_names_them(self):
        # A scan that found only the new thread and Kubernetes checks must not read as "no signals in the latest watchdog scan".
        extra = {"agentCheckErrors": 0, "stalledThreads": 2, "threadCheckFailures": 1, "orphanSubagents": 1, "stewardFaults": 3}
        _StubHandler.requests_seen = []
        res = self._triage(["stalled thread chat-x"], extra)
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)["summary"]
        for text in ("2 stalled T3 threads", "1 T3 thread check failures (the check could not read T3's state; not a stalled thread)", "1 orphaned subagents", "3 Kubernetes steward faults"):
            self.assertIn(text, summary)
        self.assertNotIn("no signals", summary)
        sent = _StubHandler.requests_seen[0]["state"]["text"]
        self.assertIn("stalled T3 threads: 2", sent)
        self.assertIn("T3 thread check failures (the check could not read T3's state; not a stalled thread): 1", sent)
        self.assertIn("orphaned subagents: 1", sent)
        self.assertIn("Kubernetes steward faults: 3", sent)

    def test_triage_reads_churning_workflow_target_candidates_and_names_them(self):
        # A scan that found only churning vouch targets must not read as "no signals in the latest watchdog scan".
        extra = {"agentCheckErrors": 0, "churnAlerts": 2}
        _StubHandler.requests_seen = []
        res = self._triage(["churn: vouch dotfiles-gardening-report (report.md): 3 max-rounds ends (3 followed by a relaunch), 17 not-passed rounds, churning for 4.8 h"], extra)
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)["summary"]
        self.assertIn("2 churning workflow targets", summary)
        self.assertNotIn("no signals", summary)
        sent = _StubHandler.requests_seen[0]["state"]["text"]
        self.assertIn("churning workflow targets: 2", sent)
        self.assertIn("dotfiles-gardening-report (report.md)", sent)

    def test_triage_still_takes_an_older_watchdogs_input_without_the_new_counts(self):
        res = self._triage(["x"], {"agentCheckErrors": 5})
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)["summary"]
        self.assertEqual(summary.split(" in the latest watchdog scan")[0], "5 agent-check errors")
        self.assertNotIn("churning", summary)

    def test_triage_refuses_a_bad_new_count(self):
        for key in ("planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes", "threadCheckFailures", "churnAlerts"):
            for bad in (-1, True, "2"):
                res = self._triage([], {key: bad})
                self.assertEqual(res.returncode, 2, (key, bad))
                self.assertEqual(res.stdout, "")

    def test_triage_fails_closed_no_verdict_and_a_non_zero_exit_when_anything_goes_wrong(self):
        def assert_closed(res, what, log_outcome):
            self.assertEqual(res.returncode, 2, f"{what}: {res.stdout!r} {res.stderr!r}")
            self.assertEqual(res.stdout, "", f"{what} printed a verdict")
            self.assertNotIn("Traceback", res.stderr)
            self.assertEqual(self._action_logs()[-1]["outcome"], log_outcome, what)

        for behavior in ("http500", "badjson"):
            _StubHandler.behavior = behavior
            assert_closed(self._triage(["SIGNAL_REAL"]), behavior, "error")
        _StubHandler.behavior = "slow"
        assert_closed(self._triage(["SIGNAL_REAL"], None, None, "--timeout", "0.05"), "timeout", "error")
        _StubHandler.behavior = "ok"
        env_nokey = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        res = self._triage(["x"], None, env_nokey)
        assert_closed(res, "no key", "error")
        self.assertIn("missing OPENROUTER_API_KEY", self._action_logs()[-1]["error"])

        # Bad input is refused as invalid-arg, and the model is never asked
        before = len(_StubHandler.requests_seen)
        assert_closed(self._run("triage", stdin_text="{not json"), "not json", "invalid-arg")
        assert_closed(self._run("triage", stdin_text="[]"), "not an object", "invalid-arg")
        assert_closed(self._run("triage", stdin_text=json.dumps({"agentCheckErrors": 1})), "missing counts", "invalid-arg")
        assert_closed(self._triage([], {"crashedRuns": -1}), "negative count", "invalid-arg")
        assert_closed(self._triage([], {"traceErrors": True}), "boolean count", "invalid-arg")
        assert_closed(self._run("triage", stdin_text=json.dumps({"agentCheckErrors": 0, "workflowFailures": 0, "crashedRuns": 0, "traceErrors": 0, "details": [1]})), "details not strings", "invalid-arg")
        assert_closed(self._triage(["x"], None, None, "--model", "openai/gpt-5"), "unapproved model", "invalid-arg")
        self.assertEqual(len(_StubHandler.requests_seen), before)

    def test_vouch_is_no_longer_an_agent_check_command_and_an_old_kill_switch_still_holds(self):
        # --help lists claim-check (not vouch) in its top-level description
        r_help = self._run("--help")
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        self.assertIn("claim-check", r_help.stdout)
        self.assertNotIn("vouch", r_help.stdout)
        # F1.1: `vouch` is the standalone byte-bound command now. Here it is an argparse "invalid choice", not a refusal (both exit 2).
        r = self._run("vouch", "--claim-file", "x", "--evidence-file", "y")
        self.assertEqual(r.returncode, 2)
        self.assertIn("invalid choice: 'vouch'", r.stderr)
        self.assertNotIn("playbook:", r.stderr)  # a refusal names its playbook; this is a usage error
        # `mode vouch ...` is an unknown rule, not an alias.
        r_mode = self._run("mode", "vouch", "off")
        self.assertEqual(r_mode.returncode, 2)
        self.assertIn("unknown rule", r_mode.stderr)
        # A kill switch saved under the old name keeps claim-check off after the rename, and the old key is not listed.
        state = self.root / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "modes.json").write_text(json.dumps({"vouch": "off"}))
        before = len(_StubHandler.requests_seen)
        r_off = self._run(*self._claim_check_files("c", "POSITIVE_CASE"))
        self.assertEqual(r_off.returncode, 0)
        self.assertEqual(len(_StubHandler.requests_seen), before)
        self.assertEqual(self._action_logs()[-1]["outcome"], "skipped-off")
        status = self._run("mode", "status").stdout
        self.assertIn("claim-check\toff", status)
        self.assertNotIn("vouch", [line.split("\t")[0] for line in status.splitlines()])  # no rule named `vouch` (a name that only contains it, `unvouched-artifact`, is fine)
        # A mode set under the new name wins over the old key.
        self.assertEqual(self._run("mode", "claim-check", "always").returncode, 0)
        self.assertEqual(self._run(*self._claim_check_files("c", "POSITIVE_CASE")).returncode, 2)

    def test_every_stop_rule_has_a_balanced_gold_set_that_bench_accepts(self):
        """Each Stop rule and intent-preservation ship gold/<rule>.jsonl: well-formed rows, >=40 positives and >=40 negatives, no duplicates, and bench reads it."""
        stop_rules = sorted(self._stop_rule_names())
        self.assertEqual(stop_rules, ["quantitative-show-work", "unlinked-report", "unverified-assertion", "unvouched-artifact"])
        for rule in [*stop_rules, "intent-preservation"]:
            gold = PKG / "gold" / f"{rule}.jsonl"
            self.assertTrue(gold.is_file(), f"missing gold set for stop rule {rule}")
            rows = [json.loads(line) for line in gold.read_text(encoding="utf-8").splitlines() if line.strip()]
            for i, row in enumerate(rows, 1):
                self.assertEqual(set(row), {"text", "expected"}, f"{rule} row {i}")
                self.assertIsInstance(row["text"], str, f"{rule} row {i}")
                self.assertTrue(row["text"].strip(), f"{rule} row {i}")
                self.assertIsInstance(row["expected"], bool, f"{rule} row {i}")
            positives = sum(1 for r in rows if r["expected"])
            negatives = len(rows) - positives
            self.assertGreaterEqual(positives, 40, rule)
            self.assertGreaterEqual(negatives, 40, rule)
            self.assertEqual(len({r["text"] for r in rows}), len(rows), f"{rule}: duplicate gold text")
            # The CLI accepts the file as a bench input (rule exists, rows parse). The stub model is not a real classifier, so only the counts are checked.
            r = self._run("bench", "--rule", rule, "--gold", str(gold))
            self.assertIn(r.returncode, (0, 2), r.stderr)
            self.assertIn(f"pos={positives} neg={negatives}", r.stdout, rule)

    def test_the_plan_gold_set_is_balanced_unique_and_benches_with_kind_plan(self):
        gold = PKG / "gold" / "intent-preservation-plan.jsonl"
        rows = [json.loads(line) for line in gold.read_text(encoding="utf-8").splitlines() if line.strip()]
        for i, row in enumerate(rows, 1):
            self.assertEqual(set(row), {"text", "expected"}, f"row {i}")
            self.assertIsInstance(row["expected"], bool, f"row {i}")
            self.assertTrue(row["text"].startswith("OWNER INTENT:\n"), f"row {i}")
            self.assertIn("\n\nBRIEF / ASKS:\n", row["text"], f"row {i}")
            self.assertIn("\n\nPLAN (a proposal; nothing is built yet):\n", row["text"], f"row {i}")
        positives = sum(1 for r in rows if r["expected"])
        self.assertGreaterEqual(positives, 40)
        self.assertGreaterEqual(len(rows) - positives, 40)
        self.assertEqual(len({r["text"] for r in rows}), len(rows), "duplicate plan gold text")
        r = self._run("bench", "--rule", "intent-preservation", "--kind", "plan", "--gold", str(gold))
        self.assertIn(r.returncode, (0, 2), r.stderr)
        self.assertIn(f"pos={positives} neg={len(rows) - positives}", r.stdout)

    @staticmethod
    def _all_rules():
        import sys

        sys.path.insert(0, str(PKG.parent))
        try:
            from agent_check.domain.models import ALL_RULES  # pure domain module: no I/O
        finally:
            sys.path.pop(0)
        return ALL_RULES

    @staticmethod
    def _stop_rule_names():
        import sys

        sys.path.insert(0, str(PKG.parent))
        try:
            from agent_check.domain.models import STOP_RULES  # pure domain module: no I/O
        finally:
            sys.path.pop(0)
        return STOP_RULES.keys()

    @staticmethod
    def _state_adapter(state_dir):
        import sys

        sys.path.insert(0, str(PKG.parent))
        try:
            from agent_check.adapters.storage import FileStateAdapter
            from agent_check.domain.models import CheckMode
        finally:
            sys.path.pop(0)
        return FileStateAdapter(Path(state_dir)), CheckMode

    # ---- retry wrapper: one retry of a transient failure inside one wall-clock deadline (openrouter.py RetryingClassifier, cli.py --timeout/--deadline) ----

    def _clean_message(self):
        msg = self.root / "clean.txt"
        msg.write_text("Checked the file at path:10.")
        return msg

    def _stop_rows(self):
        return [r for r in self._action_logs() if r["action"] == "stop"]

    def test_retry_a_hung_first_request_is_retried_and_passes(self):
        _StubHandler.behavior = "hang_once"
        r = self._run("stop", "--message-file", str(self._clean_message()), "--rule", "unverified-assertion", "--timeout", "0.3", "--deadline", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([row["outcome"] for row in self._stop_rows()], ["pass"])
        self.assertEqual(len(_StubHandler.requests_seen), 2)

    def test_retry_a_503_and_a_truncated_body_are_retried_but_a_4xx_and_bad_json_are_not(self):
        msg = self._clean_message()
        for behavior in ("http503_once", "truncated_once"):
            _StubHandler.behavior = behavior
            _StubHandler.requests_seen = []
            r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--timeout", "2", "--deadline", "5")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self._stop_rows()[-1]["outcome"], "pass", behavior)
            self.assertEqual(len(_StubHandler.requests_seen), 2, behavior)
        for behavior, cause in (("http400", "openrouter HTTP 400"), ("badjson", "invalid JSON")):
            _StubHandler.behavior = behavior
            _StubHandler.requests_seen = []
            r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--timeout", "2", "--deadline", "5")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(_StubHandler.requests_seen), 1, behavior)
            row = self._stop_rows()[-1]
            self.assertEqual(row["outcome"], "error-let-through", behavior)
            self.assertIn(cause, row["error"])

    def test_retry_deadline_clamps_the_attempt_so_the_run_ends_inside_it(self):
        # Each answer takes 0.8 s. With batch_limit=1, --timeout 1 alone would let all rules finish; --deadline 2 leaves rule 3 about 0.4 s.
        routing_file = Path(self.env["AGENT_CHECK_ROUTING_FILE"])
        cfg = json.loads(routing_file.read_text(encoding="utf-8"))
        cfg["roles"]["stop"]["batch_limit"] = 1
        routing_file.write_text(json.dumps(cfg), encoding="utf-8")
        _StubHandler.behavior = "slow_ok"
        t0 = time.monotonic()
        r = self._run("stop", "--message-file", str(self._clean_message()), "--timeout", "1", "--deadline", "2")
        wall = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = self._stop_rows()
        self.assertEqual([row["outcome"] for row in rows], ["pass", "pass", "error-let-through"])
        self.assertEqual(len(_StubHandler.requests_seen), 3)
        self.assertLessEqual(wall, 3.0)

    def test_retry_a_server_that_always_answers_late_gives_one_error_row_and_stops_the_run(self):
        _StubHandler.behavior = "always_slow"
        r = self._run("stop", "--message-file", str(self._clean_message()), "--timeout", "0.3", "--deadline", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = self._stop_rows()
        self.assertEqual([row["outcome"] for row in rows], ["error-let-through"])
        self.assertEqual(len(_StubHandler.requests_seen), 2, "one try and one retry")

    def test_retry_the_key_lookup_counts_against_the_deadline(self):
        op_stub = self.root / "slow_op.sh"
        op_stub.write_text("#!/bin/sh\nsleep 1.2\necho sk-or-v1-test-from-slow-stub\n", encoding="utf-8")
        op_stub.chmod(0o755)
        env = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_OP_HELPER": str(op_stub)}
        _StubHandler.behavior = "always_slow"  # an `ok` stub would pass in time and prove nothing
        t0 = time.monotonic()
        r = self._run("stop", "--message-file", str(self._clean_message()), "--rule", "unverified-assertion", "--timeout", "8", "--deadline", "1.5", env=env)
        wall = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._stop_rows()[-1]["outcome"], "error-let-through")
        self.assertLess(wall, 2.5)

    def test_retry_bench_retries_a_hung_request_and_finishes_without_error(self):
        _StubHandler.behavior = "hang_once"
        gold = self.root / "one.jsonl"
        gold.write_text(json.dumps({"text": "clean", "expected": False}) + "\n")
        r = self._run("bench", "--rule", "quantitative-show-work", "--gold", str(gold), "--timeout", "0.3", "--deadline", "3")
        self.assertIn("NOT_ELIGIBLE", r.stdout)  # one sample is too few: the point is that it ran
        self.assertEqual(self._action_logs()[-1]["outcome"], "not-eligible")
        self.assertEqual(len(_StubHandler.requests_seen), 2)

    def test_retry_the_stop_defaults_are_a_20_s_deadline_and_an_8_s_attempt(self):
        r = self._run("stop", "--help")
        self.assertIn("default 8", r.stdout)
        self.assertIn("default 20", r.stdout)
        b = self._run("bench", "--help")
        self.assertIn("--deadline", b.stdout)
        # triage, intent and claim-check keep their 5 s timeout and have no wrapper (no --deadline).
        for cmd in ("triage", "intent", "claim-check"):
            h = self._run(cmd, "--help").stdout
            self.assertIn("--timeout", h, cmd)
            self.assertNotIn("--deadline", h, cmd)

    def _modes(self):
        out = {}
        for line in self._run("mode", "status").stdout.splitlines():
            name, _, mode = line.partition("\t")
            out[name] = mode
        return out

    def test_mode_default_clears_the_saved_mode_and_the_old_name_and_logs_a_mode_reset(self):
        modes_file = self.root / "state/modes.json"
        modes_file.parent.mkdir(parents=True, exist_ok=True)
        # A kill switch saved under the old name `vouch` still holds for claim-check until it is reset.
        modes_file.write_text(json.dumps({"vouch": "off", "unlinked-report": "off", "keep-me": "x"}))
        self.assertEqual(self._modes()["claim-check"], "off")
        r = self._run("mode", "claim-check", "default")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "reset claim-check -> default")
        self.assertEqual(self._modes()["claim-check"], "always")
        saved = json.loads(modes_file.read_text())
        self.assertNotIn("vouch", saved)
        self.assertEqual(saved["unlinked-report"], "off", "another rule's mode is untouched")
        self.assertEqual(saved["keep-me"], "x")
        row = self._action_logs()[-1]
        self.assertEqual((row["action"], row["rule"], row["outcome"], row["mode"]), ("mode", "claim-check", "mode-reset", "always"))

    def test_mode_all_default_restores_every_rules_default_and_a_missing_file_is_a_no_op(self):
        self.assertEqual(self._run("mode", "all", "count").returncode, 0)
        self.assertEqual(set(self._modes().values()), {"count"})
        r = self._run("mode", "all", "default")
        self.assertEqual(r.returncode, 0, r.stderr)
        modes = self._modes()
        for rule, spec in self._all_rules().items():
            self.assertEqual(modes[rule], spec.default_mode.value, rule)
        self.assertEqual(modes["claim-check"], "always")
        rows = [x for x in self._action_logs() if x["outcome"] == "mode-reset"]
        self.assertEqual(sorted(x["rule"] for x in rows), sorted(modes))
        # No file and no key: nothing is created, but the reset is still logged.
        (self.root / "state/modes.json").unlink()
        self.assertEqual(self._run("mode", "intent-preservation", "default").returncode, 0)
        self.assertFalse((self.root / "state/modes.json").exists())
        self.assertEqual(self._action_logs()[-1]["outcome"], "mode-reset")
        bad = self._run("mode", "no-such-rule", "default")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("unknown rule", bad.stderr)

    def test_graduated_defaults_once_per_rule_while_the_dataclass_default_stays_count(self):
        rules = self._all_rules()
        modes = self._modes()  # an empty state dir: the code defaults
        for rule in ("unverified-assertion", "quantitative-show-work", "unlinked-report", "intent-preservation"):
            self.assertEqual(modes[rule], "once", rule)
            self.assertEqual(rules[rule].default_mode.value, "once", rule)
        self.assertEqual(modes["claim-check"], "always")
        # `unvouched-artifact` has not graduated: it ships in shadow mode until its bench and `dotfiles#1324`'s exit gate allow the flip to once.
        self.assertEqual(modes["unvouched-artifact"], "count")
        self.assertEqual(rules["unvouched-artifact"].default_mode.value, "count")
        # The graduation is per rule: a rule that is not listed above still starts in shadow mode.
        self.assertEqual(type(rules["claim-check"])("x", "y", "z").default_mode.value, "count")
        self.assertEqual(self._run("mode", "all", "count").returncode, 0)
        self.assertEqual(set(self._modes().values()), {"count"}, "a saved mode beats the default")
        self.assertEqual(self._run("mode", "all", "default").returncode, 0)
        self.assertEqual(self._modes()["unvouched-artifact"], "count")
        self.assertEqual(self._modes()["intent-preservation"], "once")
        self.assertEqual(self._modes()["claim-check"], "always")

    def test_a_stop_rule_refuses_on_its_default_once_with_no_modes_file(self):
        msg = self.root / "flag.txt"
        msg.write_text("T3 Code doesn't have workflows.")
        r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "g1")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self._action_logs()[-1]["mode"], "once")
        again = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "g1")
        self.assertEqual(again.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "let-through")

    def test_engine_run_mode_reset_clears_the_saved_mode_and_logs_one_row_per_rule(self):
        """The `engine` use case itself (the CLI test above goes through it too): it drops the saved and the legacy key and records the default."""
        import sys

        sys.path.insert(0, str(PKG.parent))
        try:
            from agent_check.adapters.storage import JsonlLogAdapter
            from agent_check.usecases import engine
        finally:
            sys.path.pop(0)
        state_dir = self.root / "engine-state"
        adapter, CheckMode = self._state_adapter(state_dir)
        adapter.set_mode("unlinked-report", CheckMode.OFF)
        (state_dir / "modes.json").write_text(json.dumps({"vouch": "off", "unlinked-report": "off", "keep": "x"}))
        log = JsonlLogAdapter(action_log=self.root / "engine-actions.jsonl", guard_log=self.root / "engine-guard.jsonl")
        ids = iter("abcdefghij")
        names = engine.run_mode_reset(
            target="claim-check", state=adapter, log=log, now_utc=lambda: "2026-01-01T00:00:00+00:00", new_id=lambda: next(ids), session="s1"
        )
        self.assertEqual(names, ["claim-check"])
        self.assertEqual(json.loads((state_dir / "modes.json").read_text()), {"unlinked-report": "off", "keep": "x"})
        rows = [json.loads(line) for line in (self.root / "engine-actions.jsonl").read_text().splitlines()]
        self.assertEqual([(r["action"], r["rule"], r["outcome"], r["mode"], r["session"]) for r in rows], [("mode", "claim-check", "mode-reset", "always", "s1")])
        everything = engine.run_mode_reset(
            target="all", state=adapter, log=log, now_utc=lambda: "2026-01-01T00:00:01+00:00", new_id=lambda: next(ids), session=None
        )
        self.assertEqual(sorted(everything), sorted(self._all_rules()))
        self.assertEqual(json.loads((state_dir / "modes.json").read_text()), {"keep": "x"})
        with self.assertRaises(ValueError):
            engine.run_mode_reset(target="nope", state=adapter, log=log, now_utc=lambda: "", new_id=lambda: "z", session=None)

    def test_modes_json_writes_are_atomic(self):
        from unittest import mock

        state_dir = self.root / "atomic-state"
        adapter, CheckMode = self._state_adapter(state_dir)
        adapter.set_mode("unlinked-report", CheckMode.OFF)
        modes = state_dir / "modes.json"
        self.assertEqual(json.loads(modes.read_text()), {"unlinked-report": "off"})
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["modes.json"], "temp file left behind after a good write")

        # A write that fails part-way (the replace step) leaves the old file intact and removes its temp file.
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                adapter.set_mode("unlinked-report", CheckMode.ALWAYS)
        self.assertEqual(json.loads(modes.read_text()), {"unlinked-report": "off"})
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["modes.json"], "temp file left behind after a failed write")

        # A reader racing many writers only ever sees a complete, valid file (the old content or a new one, never a half-written one).
        stop = threading.Event()
        bad = []

        def reader():
            while not stop.is_set():
                try:
                    data = json.loads(modes.read_text())
                    if not isinstance(data, dict) or "unlinked-report" not in data:
                        bad.append(data)
                except (ValueError, OSError) as exc:
                    bad.append(repr(exc))

        t = threading.Thread(target=reader)
        t.start()
        try:
            for i in range(300):
                adapter.set_mode("unlinked-report", CheckMode.COUNT if i % 2 else CheckMode.OFF)
        finally:
            stop.set()
            t.join()
        self.assertEqual(bad, [], "a reader saw a partial modes.json")
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["modes.json"])

    def test_claude_settings_stop_hook_is_personal_only(self):
        import shutil
        if not shutil.which("chezmoi") or not shutil.which("jq"):
            self.skipTest("chezmoi or jq not installed")
        cfg = self.root / "chezmoi.yaml"
        cfg.write_text("{}\n", encoding="utf-8")
        tmpl = (REPO / "dot_claude" / "modify_settings.json.tmpl").read_text(encoding="utf-8")
        for profile, want in (("personal", True), ("axon-work-computer", False)):
            sc = subprocess.run(
                [
                    "chezmoi", "--source", str(REPO), "--config", str(cfg),
                    "execute-template", "--override-data", json.dumps({"profile": profile}),
                ],
                input=tmpl, capture_output=True, text=True, check=True,
            ).stdout
            out = subprocess.run(["bash", "-c", sc], input="{}", capture_output=True, text=True, check=True).stdout
            data = json.loads(out)
            stop_cmds = [h["command"] for g in data.get("hooks", {}).get("Stop", []) for h in g.get("hooks", [])]
            has_ac = any("bin/agent-check" in c for c in stop_cmds)
            self.assertEqual(has_ac, want, f"profile={profile} stop_cmds={stop_cmds}")


class UnvouchedArtifactTests(unittest.TestCase):
    """The `unvouched-artifact` Stop rule: the classifier says "this reply hands off a sign-off document", then the files and shartifacts links it names are looked up."""

    PLAN = "I wrote the migration plan: please review and sign off. POSITIVE_CASE "

    @classmethod
    def setUpClass(cls):
        import sys

        sys.path.insert(0, str(PKG.parent))
        sys.path.insert(0, str(REPO / "tests/shartifact-vouch"))
        cls.sys = sys
        from agent_check.domain import models
        from agent_check.usecases import engine

        cls.models, cls.engine = models, engine
        import support  # tests/shartifact-vouch/support.py: a fake shartifacts server and a fake `vouch`

        cls.support = support
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _StubHandler.behavior = "ok"
        _StubHandler.requests_seen = []
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        routing_file = self.root / "system1-routing.json"
        routing_file.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.shartifacts = self.support.FakeShartifacts()
        self.vouched = self.root / "vouched.txt"
        self.vouched.write_text("")
        self.vouch = self.support.write_fake_vouch(self.root)
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.port}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-secret-value-12345",
            "T3CODE_THREAD_ID": "thread-ua-1",
            "AGENT_CHECK_VOUCH_BIN": str(self.vouch),
            "SHARTIFACT_API_URL": self.shartifacts.url,
            "FAKE_VOUCHED": str(self.vouched),
            "HOME": str(self.root / "home"),
        }

    def tearDown(self):
        self.shartifacts.close()
        self.tmp.cleanup()

    # --- helpers -------------------------------------------------------------------------------------------------------------------------------------
    def doc(self, name, text):
        path = self.root / name
        path.write_text(text)
        return path

    def vouch_file(self, path):
        with self.vouched.open("a") as handle:
            handle.write(self.support.sha(Path(path).read_bytes()) + "\n")

    def run_cli(self, *args, stdin=None, env=None):
        if old_suite.OLD:
            return subprocess.run([str(CLI), *args], env=env or self.env, input=stdin, capture_output=True, text=True, timeout=30)
        return inproc.run(CLI, *args, env=env or self.env, input=stdin, timeout=30, isolated=False)

    def stop(self, reply, *, mode="once", turn="t1", extra=(), payload=None, env=None):
        if mode:
            self.run_cli("mode", "unvouched-artifact", mode)
        if payload is not None:
            return self.run_cli("stop", "--rule", "unvouched-artifact", *extra, stdin=json.dumps({"last_assistant_message": reply, "session_id": "ua", "turn_id": turn, **payload}), env=env)
        return self.run_cli("stop", "--rule", "unvouched-artifact", "--turn-key", turn, *extra, stdin=json.dumps({"last_assistant_message": reply, "session_id": "ua"}), env=env)

    def rows(self):
        path = self.root / "state/agent-check.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip() and json.loads(x)["rule"] == "unvouched-artifact" and json.loads(x)["action"] == "stop"] if path.exists() else []

    def last(self):
        return self.rows()[-1]["outcome"]

    # --- the pure reference extractor ---------------------------------------------------------------------------------------------------------------
    def test_extract_artifact_refs_reads_paths_links_and_strips_decoration(self):
        refs = self.models.extract_artifact_refs
        P, A = (lambda v: self.models.ArtifactRef("path", v)), (lambda v: self.models.ArtifactRef("artifact", v))
        self.assertEqual(refs("Plan: `/tmp/x/plan.md`, also ~/notes/audit.md."), [P("/tmp/x/plan.md"), P("~/notes/audit.md")])
        self.assertEqual(refs("see file:///home/u/r/report.html;"), [P("/home/u/r/report.html")])
        self.assertEqual(refs("(/tmp/a.md)"), [P("/tmp/a.md")])
        self.assertEqual(refs("docs/design/x.md", "/home/u/proj"), [P("/home/u/proj/docs/design/x.md")])
        self.assertEqual(refs("docs/design/x.md"), [], "a relative path with no cwd cannot be checked")
        self.assertEqual(refs("README.md and notes.html have no directory part", "/home/u"), [], "a bare file name is not a hand-off path")
        self.assertEqual(refs("a/b.md", "/h/../x"), [P("/x/a/b.md")], "the resolved path is normalised")
        for link in ("https://shartifacts.internal.cartwmic.com/view/abc_1", "https://shartifacts.internal.cartwmic.com/a/abc_1", "https://shartifacts.internal.cartwmic.com/preview/abc_1,"):
            self.assertEqual(refs(f"read {link}"), [A("abc_1")], link)
        self.assertEqual(refs("https://github.com/o/r/blob/main/docs/a.md"), [], "a web link is not a file")
        self.assertEqual(refs("/tmp/a.md and /tmp/a.md again, then /tmp/b.md"), [P("/tmp/a.md"), P("/tmp/b.md")], "order kept, no duplicates")
        self.assertEqual(refs("/tmp/code.py and /tmp/data.json"), [], "only .md and .html files count")

    # --- the engine, with fakes ---------------------------------------------------------------------------------------------------------------------
    def engine_run(self, text, *, verify_path=None, verify_artifact=None, mode="once", rules=("unvouched-artifact",), classify=None, remaining=None, cwd=None):
        engine, models = self.engine, self.models
        rows, refusals, modes, seen = [], [], {"unvouched-artifact": models.CheckMode(mode)}, set()

        class State:
            def get_mode(self, rule, default):
                return modes.get(rule, default)

            def has_seen_refusal(self, key):
                return key in seen

            def mark_refusal_seen(self, key):
                seen.add(key)

        class Log:
            def record_action(self, **kw):
                rows.append(kw)

            def record_refusal(self, **kw):
                refusals.append(kw)

        class Classifier:
            def classify(self, model, question, body):
                if classify:
                    return classify(question.instructions, body)
                return models.DecisionVerdict(positive="POSITIVE_CASE" in body, confidence=0.9 if "POSITIVE_CASE" in body else 0.1, model=model)

            def classify_many(self, model, questions, body):
                scored = []
                for q in questions:
                    v = classify(q.instructions, body) if classify else models.DecisionVerdict(
                        positive="POSITIVE_CASE" in body, confidence=0.9 if "POSITIVE_CASE" in body else 0.1, model=model
                    )
                    scored.append((q.id, v.confidence))
                return models.ManyVerdict(
                    scores=tuple(s for _, s in scored),
                    model=model,
                    answers=tuple(scored),
                    returned_model=model,
                )

        class Verifier:
            def verify_path(self, path, budget_s):
                return (verify_path or (lambda p, b: engine.VerifyResult.PASSED))(path, budget_s)

            def verify_artifact(self, artifact_id, budget_s):
                return (verify_artifact or (lambda a, b: engine.VerifyResult.PASSED))(artifact_id, budget_s)

        ids = iter(range(1000))
        outcomes = engine.run_stop_check(
            message_text=text, model=models.DEFAULT_MODEL, rules=list(rules), session="s", turn_key="k", classifier=Classifier(), state=State(), log=Log(),
            now_utc=lambda: "2026-01-01T00:00:00+00:00", now_ms=lambda: 0, new_id=lambda: str(next(ids)), verifier=Verifier(), cwd=cwd, remaining_s=remaining,
        )
        return outcomes, rows, refusals, seen

    def test_engine_a_classifier_negative_passes_without_looking_anything_up(self):
        V = self.engine.VerifyResult
        called = []
        out, rows, *_ = self.engine_run("The tests pass.", verify_path=lambda p, b: called.append(p) or V.UNVOUCHED)
        self.assertEqual([o.outcome for o in out], ["pass"])
        self.assertEqual(called, [])

    def test_engine_vouched_files_and_draft_artifacts_pass_and_an_unvouched_one_is_refused(self):
        V = self.engine.VerifyResult
        out, rows, *_ = self.engine_run(self.PLAN + "/tmp/a.md and /tmp/b.md")
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(0, "pass-vouched")])
        out, *_ = self.engine_run(self.PLAN + "https://shartifacts.internal.cartwmic.com/view/zz9", verify_artifact=lambda a, b: V.DRAFT)
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(0, "pass-vouched")])
        out, rows, refusals, seen = self.engine_run(self.PLAN + "/tmp/a.md and /tmp/b.md", verify_path=lambda p, b: V.PASSED if p.endswith("a.md") else V.UNVOUCHED)
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(2, "refused")])
        self.assertIn("agent-check [unvouched-artifact / playbook:7a6b8cfe]", out[0].message)
        self.assertIn("/tmp/b.md", out[0].message)
        self.assertNotIn("/tmp/a.md", out[0].message)
        self.assertIn("`vouch verify FILE` at level `sign-off`", out[0].message)
        self.assertIn("agent-check mode unvouched-artifact off", out[0].message)
        self.assertEqual(rows[-1]["outcome"], "refused")
        self.assertEqual(len(refusals), 1)

    def test_engine_shartifacts_link_vouched_draft_and_unvouched(self):
        V = self.engine.VerifyResult
        link = "https://shartifacts.internal.cartwmic.com/a/q1w2"
        seen_ids = []
        for result, want in ((V.PASSED, (0, "pass-vouched")), (V.DRAFT, (0, "pass-vouched")), (V.UNVOUCHED, (2, "refused"))):
            out, *_ = self.engine_run(self.PLAN + link, verify_artifact=lambda a, b, r=result: seen_ids.append(a) or r)
            self.assertEqual((out[0].exit_code, out[0].outcome), want, result)
        self.assertEqual(set(seen_ids), {"q1w2"})

    def test_engine_a_hand_off_with_no_path_or_link_is_refused_once(self):
        out, rows, _, seen = self.engine_run(self.PLAN + "It is attached above.")
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(2, "no-path-refused")])
        self.assertIn("names no file path or shartifacts link", out[0].message)
        self.assertEqual(rows[-1]["outcome"], "no-path-refused")
        self.assertEqual(len(seen), 1, "the refusal is remembered for this turn (the CLI test proves the retry goes through)")

    def test_engine_once_mode_refuses_then_lets_the_retry_through_and_count_never_refuses(self):
        V = self.engine.VerifyResult
        unvouched = lambda p, b: V.UNVOUCHED
        out, *_ = self.engine_run(self.PLAN + "/tmp/a.md", verify_path=unvouched, mode="count")
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(0, "counted")])
        out, *_ = self.engine_run(self.PLAN + "/tmp/a.md", verify_path=unvouched, mode="off")
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(0, "skipped-off")])
        out, *_ = self.engine_run(self.PLAN + "/tmp/a.md", verify_path=unvouched, mode="always")
        self.assertEqual([(o.exit_code, o.outcome) for o in out], [(2, "refused")])

    def test_engine_a_verifier_error_fails_open_and_is_not_the_outage_signal(self):
        V = self.engine.VerifyResult
        for what, kw in (
            ("unreadable", {"verify_path": lambda p, b: V.UNREADABLE}),
            ("raises", {"verify_path": lambda p, b: (_ for _ in ()).throw(RuntimeError("boom"))}),
            ("no time left", {"remaining": lambda: 0.01}),
        ):
            out, rows, *_ = self.engine_run(self.PLAN + "/tmp/a.md", rules=("unvouched-artifact", "unverified-assertion"), mode="once", **kw)
            self.assertEqual([(o.rule, o.outcome) for o in out][0], ("unvouched-artifact", "verify-error-let-through"), what)
            self.assertEqual(len(out), 2, f"{what}: the other Stop rules still run after a verifier error")
            self.assertEqual(out[1].rule, "unverified-assertion")
            self.assertEqual(out[0].exit_code, 0)
        # whereas a classifier error is the outage signal and ends the run of the rules after it
        def boom(question, body):
            raise RuntimeError("down")

        out, *_ = self.engine_run(self.PLAN, rules=("unvouched-artifact", "unverified-assertion"), classify=boom)
        self.assertEqual([o.outcome for o in out], ["error-let-through"])

    def test_engine_each_verifier_call_gets_at_most_five_seconds_and_never_more_than_what_is_left(self):
        V = self.engine.VerifyResult
        budgets = []
        self.engine_run(self.PLAN + "/tmp/a.md /tmp/b.md", verify_path=lambda p, b: budgets.append(b) or V.PASSED, remaining=lambda: 100.0)
        self.assertEqual(budgets, [5.0, 5.0])
        budgets.clear()
        self.engine_run(self.PLAN + "/tmp/a.md", verify_path=lambda p, b: budgets.append(b) or V.PASSED, remaining=lambda: 1.5)
        self.assertEqual(budgets, [1.5])

    def test_engine_resolves_a_relative_path_against_the_payload_cwd(self):
        V = self.engine.VerifyResult
        got = []
        self.engine_run(self.PLAN + "docs/x.md", verify_path=lambda p, b: got.append(p) or V.PASSED, cwd="/home/u/proj")
        self.assertEqual(got, ["/home/u/proj/docs/x.md"])

    # --- the real CLI, a real stub model server, a fake vouch and a fake shartifacts host ---------------------------------------------------------------------
    def test_cli_unvouched_file_is_refused_once_and_the_retry_goes_through(self):
        plan = self.doc("plan.md", "# Plan\n")
        r = self.stop(self.PLAN + str(plan))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("agent-check [unvouched-artifact / playbook:7a6b8cfe]", r.stderr)
        self.assertEqual(self.last(), "refused")
        again = self.stop(self.PLAN + str(plan), mode=None)  # the same turn key
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.last(), "let-through")

    def test_cli_stop_hook_active_is_pass_retry_with_no_model_call_and_no_lookup(self):
        plan = self.doc("plan.md", "# Plan\n")
        before = len(_StubHandler.requests_seen)
        r = self.stop(self.PLAN + str(plan), payload={"stop_hook_active": True})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), before)
        rows = [json.loads(x) for x in (self.root / "state/agent-check.jsonl").read_text().splitlines()]
        self.assertEqual(rows[-1]["outcome"], "pass-retry")

    def test_cli_a_vouched_file_passes_and_a_changed_byte_does_not(self):
        plan = self.doc("plan.md", "# Plan\nbody\n")
        self.vouch_file(plan)
        self.assertEqual(self.stop(self.PLAN + str(plan)).returncode, 0)
        self.assertEqual(self.last(), "pass-vouched")
        plan.write_text("# Plan\nbody changed\n")
        r = self.stop(self.PLAN + str(plan), turn="t2")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.last(), "refused")

    def test_cli_a_relative_path_resolves_against_the_payload_cwd(self):
        (self.root / "docs").mkdir()
        plan = self.doc("docs/design.md", "# Design\n")
        self.vouch_file(plan)
        r = self.stop(self.PLAN + "docs/design.md", payload={"cwd": str(self.root)})
        self.assertEqual((r.returncode, self.last()), (0, "pass-vouched"), r.stderr)

    def test_cli_shartifacts_links_draft_passes_vouched_passes_unvouched_refused_and_unreachable_fails_open(self):
        plan = self.doc("plan.md", "# Plan\nbody\n")
        self.vouch_file(plan)
        draft = self.shartifacts.add("[DRAFT] Plan", "anything")
        bad = self.shartifacts.add("Migration plan", "no marker")
        good = self.shartifacts.add("Migration plan", "<!-- vouched-file: %s -->\n# Plan\nbody\n" % plan)
        link = lambda i: "https://shartifacts.internal.cartwmic.com/view/%s" % i
        self.assertEqual(self.stop(self.PLAN + link(draft), turn="a").returncode, 0)
        self.assertEqual(self.last(), "pass-vouched")
        self.assertEqual(self.stop(self.PLAN + link(good), turn="b").returncode, 0)
        self.assertEqual(self.last(), "pass-vouched")
        r = self.stop(self.PLAN + link(bad), turn="c")
        self.assertEqual((r.returncode, self.last()), (2, "refused"))
        self.shartifacts.fail_get = True
        r = self.stop(self.PLAN + link(good), turn="d")
        self.assertEqual((r.returncode, self.last()), (0, "verify-error-let-through"))

    def test_cli_a_hand_off_with_no_path_is_refused_once(self):
        r = self.stop(self.PLAN + "It is attached above.")
        self.assertEqual((r.returncode, self.last()), (2, "no-path-refused"))
        self.assertIn("names no file path or shartifacts link", r.stderr)
        again = self.stop(self.PLAN + "It is attached above.", mode=None)
        self.assertEqual((again.returncode, self.last()), (0, "let-through"))

    def test_cli_the_kill_switch_and_count_mode_never_block(self):
        plan = self.doc("plan.md", "# Plan\n")
        self.assertEqual(self.stop(self.PLAN + str(plan), mode="off").returncode, 0)
        self.assertEqual(self.last(), "skipped-off")
        self.assertEqual(self.stop(self.PLAN + str(plan), mode="count", turn="c").returncode, 0)
        self.assertEqual(self.last(), "counted")
        self.assertEqual(self.run_cli("mode", "unvouched-artifact", "default").returncode, 0)
        self.assertEqual(self.stop(self.PLAN + str(plan), mode=None, turn="d").returncode, 0, "the shipped default is count: it never blocks")
        self.assertEqual(self.last(), "counted")

    def test_cli_a_missing_vouch_binary_fails_open_as_a_verifier_error(self):
        plan = self.doc("plan.md", "# Plan\n")
        env = {**self.env, "AGENT_CHECK_VOUCH_BIN": str(self.root / "nope")}
        r = self.stop(self.PLAN + str(plan), env=env)
        self.assertEqual((r.returncode, self.last()), (0, "verify-error-let-through"), r.stderr)

    def test_cli_a_vouched_shartifact_link_with_a_missing_vouch_binary_fails_open_not_refused(self):
        plan = self.doc("plan.md", "# Plan\nbody\n")
        self.vouch_file(plan)
        good = self.shartifacts.add("Migration plan", "<!-- vouched-file: %s -->\n# Plan\nbody\n" % plan)
        env = {**self.env, "AGENT_CHECK_VOUCH_BIN": str(self.root / "nope")}
        r = self.stop(self.PLAN + "https://shartifacts.internal.cartwmic.com/view/%s" % good, env=env)
        self.assertEqual((r.returncode, self.last()), (0, "verify-error-let-through"), r.stderr)

    def state_command(self, name, body):
        script = self.root / name
        script.write_text("#!/bin/sh\n%s\n" % body)
        script.chmod(0o755)
        return {**self.env, "AGENT_CHECK_VOUCH_STATE_CMD": str(script)}

    def test_cli_the_state_command_answers_are_mapped_and_anything_else_fails_open(self):
        plan = self.doc("plan.md", "# Plan\n")
        r = self.stop(self.PLAN + str(plan), env=self.state_command("says-passed", "echo passed"))
        self.assertEqual((r.returncode, self.last()), (0, "pass-vouched"), r.stderr)
        r = self.stop(self.PLAN + str(plan), env=self.state_command("says-draft", "echo draft"), turn="t-draft")
        self.assertEqual((r.returncode, self.last()), (0, "pass-vouched"), r.stderr)
        r = self.stop(self.PLAN + str(plan), env=self.state_command("says-unvouched", "echo unvouched"), turn="t-unvouched")
        self.assertEqual((r.returncode, self.last()), (2, "refused"), r.stderr)
        for name, body in (("another-word", "echo maybe"), ("exits-nonzero", "echo passed; exit 3"), ("says-nothing", "true")):
            r = self.stop(self.PLAN + str(plan), env=self.state_command(name, body), turn="t-" + name)
            self.assertEqual((r.returncode, self.last()), (0, "verify-error-let-through"), name + r.stderr)

    def test_cli_a_missing_state_command_is_unreadable_like_a_missing_vouch_on_the_work_profile(self):
        plan = self.doc("plan.md", "# Plan\n")
        env = {**self.env, "AGENT_CHECK_VOUCH_STATE_CMD": str(self.root / "no-such-command")}
        r = self.stop(self.PLAN + str(plan), env=env)
        self.assertEqual((r.returncode, self.last()), (0, "verify-error-let-through"), r.stderr)

    def test_cli_the_adapter_hands_the_vouch_command_and_the_target_to_the_state_command(self):
        record = self.root / "state-args.txt"
        env = self.state_command("records-args", 'echo "$@" > %s; echo "$SHARTIFACT_VOUCH_BIN" >> %s; echo passed' % (record, record))
        plan = self.doc("plan.md", "# Plan\n")
        self.stop(self.PLAN + str(plan), env=env)
        args, vouch_bin = record.read_text().splitlines()
        self.assertTrue(args.startswith("state --path=%s --budget " % plan), args)
        self.assertEqual(vouch_bin, str(self.vouch), "AGENT_CHECK_VOUCH_BIN reaches the state command as SHARTIFACT_VOUCH_BIN")
        good = self.shartifacts.add("Migration plan", "x")
        self.stop(self.PLAN + "https://shartifacts.internal.cartwmic.com/view/%s" % good, env=env, turn="t-art")
        self.assertTrue(record.read_text().splitlines()[0].startswith("state --artifact=%s --budget " % good))

    def test_the_child_gets_a_shorter_budget_than_the_adapter_waits_so_it_kills_a_slow_vouch_itself(self):
        from unittest import mock
        from agent_check.adapters import vouch

        seen = []

        def fake_run(argv, **kwargs):
            seen.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout="passed\n", stderr="")

        with mock.patch.object(vouch.subprocess, "run", fake_run), mock.patch.dict(os.environ, {"AGENT_CHECK_VOUCH_BIN": str(self.vouch)}):
            os.environ.pop("SHARTIFACT_VOUCH_BIN", None)
            self.assertEqual(vouch.VouchCliVerifier().verify_path("/x/plan.md", 2.0), self.engine.VerifyResult.PASSED)
            vouch.VouchCliVerifier().verify_artifact("abc", 0.1)
            self.assertNotIn("SHARTIFACT_VOUCH_BIN", os.environ, "the environment is a copy: os.environ itself is never set")
        (argv, kwargs), (argv2, kwargs2) = seen
        self.assertEqual((kwargs["timeout"], argv[-1]), (2.0, "1.7"))
        self.assertEqual((kwargs2["timeout"], argv2[-1]), (0.1, "0.05"), "a tiny budget keeps the floor and the child still gets something")
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"].get("SHARTIFACT_VOUCH_BIN"), str(self.vouch))

    def test_agent_check_never_imports_the_hooks_it_asks_about(self):
        # Design principles §7: components never import each other. The adapter runs the vouch rule's public command; no file of this package imports it, reaches into hooks/ or edits sys.path.
        offenders = []
        for source in sorted(PKG.rglob("*.py")):
            for number, line in enumerate(source.read_text().splitlines(), 1):
                code = line.split("#")[0]
                if re.search(r"^\s*(import|from)\s+(shartifact_vouch|hooks)\b", code) or "sys.path" in code or "AGENT_CHECK_VOUCH_LIB" in code:
                    offenders.append("%s:%d: %s" % (source.relative_to(PKG), number, line.strip()))
        self.assertEqual(offenders, [])

    def test_cli_a_slow_classifier_and_slow_vouch_never_outlive_the_deadline(self):
        slow = self.root / "slowvouch"
        slow.write_text("#!/bin/sh\nsleep 30\n")
        slow.chmod(0o755)
        docs = [self.doc(f"p{i}.md", f"# {i}\n") for i in range(4)]
        _StubHandler.behavior = "slow_positive"
        env = {**self.env, "AGENT_CHECK_VOUCH_BIN": str(slow)}
        started = time.monotonic()
        r = self.stop(self.PLAN + " ".join(str(d) for d in docs), extra=("--deadline", "3"), env=env)
        took = time.monotonic() - started
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(took, 8.5, "the whole run, key lookup, classifier and every vouch call, stays inside the one deadline (plus a margin)")
        self.assertEqual(self.last(), "verify-error-let-through")

    def test_the_rule_is_listed_with_its_playbook_and_runs_after_the_other_stop_rules(self):
        names = list(self.models.STOP_RULES)
        self.assertEqual(names[-1], "unvouched-artifact")
        self.assertEqual(self.models.STOP_RULES["unvouched-artifact"].playbook_id, "7a6b8cfe")
        ids = [r.playbook_id for r in self.models.ALL_RULES.values()]
        self.assertEqual(len(ids), len(set(ids)), "a playbook id is never reused")


if __name__ == "__main__":
    unittest.main()
