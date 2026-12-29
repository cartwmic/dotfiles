#!/usr/bin/env python3
"""Black-box and conformance tests for agent-check (M1/M2)."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import math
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
        if mode in ("http400", "http402"):
            self.send_response(int(mode[4:]))
            self.end_headers()
            self.wfile.write(b"bad request")
            return
        if mode == "http429" or (mode == "http429_once" and nth == 1):
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.end_headers()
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
            # real-clock: exercise the real socket read timeout against a late server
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
            "AGENT_CHECK_STOP_OFF_THREADS": str(self.root / "agent-check-stop-off-threads"),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.port}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-secret-value-12345",
            "T3CODE_THREAD_ID": "thread-test-1",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, env=None, stdin_text=None):
        return inproc.run(CLI, *args, env=env or self.env, input=stdin_text, timeout=10, isolated=False)

    def _run_with_fakes(self, *args, clock, transport, key_lookup=None, env=None):
        sys.path.insert(0, str(PKG.parent))
        saved_env = dict(os.environ)
        out, err = io.StringIO(), io.StringIO()
        try:
            from agent_check.adapters import cli as agent_check_cli

            os.environ.clear()
            os.environ.update(env or self.env)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = agent_check_cli.main(list(args), clock=clock, transport=transport, key_lookup=key_lookup)
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
            sys.path.pop(0)
        return subprocess.CompletedProcess(["agent-check", *args], rc, out.getvalue(), err.getvalue())

    @staticmethod
    def _pass_payload(req):
        body = json.loads(req.data.decode("utf-8"))
        return json.dumps(
            {
                "model": body["model"],
                "answers": {k: {"type": "noul", "noul": 0.05} for k in body["questions"]},
                "usage": {"input_tokens": 10, "output_tokens": 0},
            }
        ).encode("utf-8")

    def _action_logs(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def _guard_logs(self):
        p = self.root / "state/guard.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def test_rulebook_decisions(self):
        """Exercise each registered CLI route against the scripted decision service."""
        sys.path.insert(0, str(PKG.parent))
        try:
            from agent_check.domain.models import ALL_RULES, STOP_RULES
        finally:
            sys.path.pop(0)
        self.proved = set()
        self.assertEqual(set(ALL_RULES), set(STOP_RULES) | {"intent-preservation"})
        for rule in ALL_RULES:
            if rule == "intent-preservation":
                gold = [{"text": "The owner asked for two reports; the work has one.", "expected": True}, {"text": "The owner asked for two reports; the work has both.", "expected": False}]
            else:
                gold = [json.loads(line) for line in (PKG / "gold" / (rule + ".jsonl")).read_text().splitlines()]
                self.assertEqual({row["expected"] for row in gold}, {True, False})
            for breach in (True, False):
                with self.subTest(rule=rule, breach=breach):
                    # SCORE is the loopback server's fixed decision for this example.
                    example = next(row["text"] for row in gold if row["expected"] is breach)
                    text = f"SCORE={0.96 if breach else 0.04} {example}"
                    if rule == "intent-preservation":
                        args = self._intent_files([text])
                        result = self._run(*args, "--turn-key", str(breach))
                    else:
                        result = self._stop_json(text, f"proof-{rule}-{breach}", "--rule", rule)
                    self.assertEqual(result.returncode, 2 if breach else 0, result.stderr)
                    row = self._action_logs()[-1]
                    self.assertEqual((row["rule"], row["outcome"]), (rule, "refused" if breach else "pass"))
                    self.proved.add((rule, breach))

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

        # A run by hand (a file or a model is named) is marked, and the log of live refusals gets no row of it.
        home = {**{k: v for k, v in self.env.items() if k not in ("AGENT_OPS_STATE_DIR", "AGENT_OPS_LOG", "AGENT_HARNESS_GUARD_LOG")}, "XDG_STATE_HOME": str(self.root / "xdg")}
        self.assertEqual(self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "hand", env=home).returncode, 2)
        self.assertEqual(self._run("stop", "--rule", "unverified-assertion", env=home, stdin_text=json.dumps({"last_assistant_message": msg.read_text(), "session_id": "live"})).returncode, 2)
        checks, refusals = ([json.loads(line) for line in (self.root / "xdg" / log).read_text().splitlines()] for log in ("agent-ops/agent-check.jsonl", "agent-harness/guard.jsonl"))
        self.assertEqual(([r.get("by_hand") for r in checks], len(refusals)), ([True, None], 1))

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

    def test_existing_claims_stop_matches_its_unscored_baseline(self):
        baseline = json.loads((PKG / "claims-baseline.json").read_text())
        self.assertIsNone(baseline["reserved_score"])
        self.assertEqual(baseline["rule"], "unverified-assertion")
        boundary = baseline["refuse_at"]
        below = math.nextafter(boundary, 0.0)
        attempts = 1 + baseline["transient_retries"]
        for source in ("seed", "builtin"):
            if source == "builtin":
                self.env.pop("AGENT_CHECK_ROUTING_FILE")
                self.env["XDG_CONFIG_HOME"] = str(self.root / "empty-config")
            relay = "Tool output: 11 passed"
            claim = relay + "\nI checked the build.  All targets passed.\n"
            for text, behavior, expected, calls in (
                (relay, "ok", "skipped-relay", 0),
                (claim + f"SCORE={below}", "ok", "pass", 1),
                (claim + f"SCORE={boundary}", "http503_once", "refused", attempts),
                (claim + f"SCORE={boundary}", "ok", "let-through", 1),
                (claim + "SCORE=1", "ok", "refused", 1),
                (claim, "http429", "error-let-through", attempts),
            ):
                with self.subTest(source=source, expected=expected):
                    _StubHandler.behavior = behavior
                    _StubHandler.requests_seen = []
                    result = self._stop_json(text, "baseline-" + source)
                    self.assertEqual(result.returncode, 2 if expected == "refused" else 0, result.stderr)
                    row = self._stop_rows()[-1]
                    self.assertEqual((row["rule"], row["mode"], row["outcome"]),
                                     (baseline["rule"], baseline["mode"], expected))
                    request = {"model": baseline["model"], "state": {"text": text},
                               "questions": {baseline["rule"]: baseline["question"]}}
                    self.assertEqual(_StubHandler.requests_seen, [request] * calls,
                                     "Keep the current stop active. Run the candidate in count mode "
                                     "until scored against reserved owner answers.")

    def test_both_rules_still_run_on_a_workflow_thread(self):
        rw = self._stop_json("T3 Code doesn't have workflows.", "workflow:abc", "--rule", "unverified-assertion")
        self.assertEqual(rw.returncode, 2, rw.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), 1)
        self.assertEqual(self._action_logs()[-1]["outcome"], "refused")

        # A delegated session does not make first-hand claims into relays.
        before = len(_StubHandler.requests_seen)
        rall = self._stop_json("All 3 done.", "workflow:def", "--rule", "unverified-assertion")
        self.assertEqual(rall.returncode, 0, rall.stderr)
        rows = {r["rule"]: r["outcome"] for r in self._action_logs() if r["session"] == "workflow:def"}
        self.assertEqual(rows, {"unverified-assertion": "pass"})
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

    def test_experiments_select_only_tests_before_lookup(self):
        ref = self.root / "requested"
        helper = self.root / "lookup"
        helper.write_text('#!/bin/sh\necho "$1" >> "$HOME/requested"\nexit 1\n')
        helper.chmod(0o755)
        env = dict(self.env, HOME=str(self.root), OPENROUTER_API_KEY="", OPENROUTER_API_BASE="",
                   AGENT_CHECK_OP_HELPER=str(helper), AGENT_CHECK_DISABLE_OP="0")
        env.pop("AGENT_CHECK_OP_REF", None)
        msg = self.root / "claim.txt"
        msg.write_text("It worked.")
        model = json.loads(Path(env["AGENT_CHECK_ROUTING_FILE"]).read_text())["roles"]["stop"]["model"]
        rounds = json.dumps({"rounds": [[{"where": "file", "breaks": "comparison"}]] * 2})
        self._run("churn", env=env, stdin_text=rounds)
        self.assertEqual(ref.read_text().strip(), "op://developer/OpenRouter key - eval-system-one/credential")
        ref.unlink()
        for command in (["utility-sample"], ["churn", "--model", model],
                        ["stop", "--message-file", str(msg), "--rule", "unverified-assertion"]):
            with self.subTest(command=command):
                self._run(*command, env=env, stdin_text=rounds)
                self.assertEqual(ref.read_text().strip(), "op://developer/OpenRouter key - tests/credential")
                ref.unlink()
                for override in ({"AGENT_CHECK_OP_REF": "op://developer/OpenRouter key - eval-system-one/credential"},
                                 {"OPENROUTER_API_KEY": self.env["OPENROUTER_API_KEY"]}):
                    result = self._run(*command, env={**env, **override}, stdin_text=rounds)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("Experiments require the tests key", result.stderr)
                    self.assertFalse(ref.exists())

    def test_retired_commands_are_not_in_agent_check(self):
        r_help = self._run("--help")
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        for retired in ("vouch", "claim-check", "bench", "confirm"):
            self.assertNotIn(retired, r_help.stdout)
            r = self._run(retired)
            self.assertEqual(r.returncode, 2)
            self.assertIn(f"invalid choice: '{retired}'", r.stderr)

    def test_every_stop_rule_has_a_balanced_gold_set(self):
        """Each Stop rule ships gold/<rule>.jsonl: well-formed rows, >=40 positives and >=40 negatives, no duplicates."""
        stop_rules = sorted(self._stop_rule_names())
        self.assertEqual(stop_rules, ["unverified-assertion"])
        for rule in stop_rules:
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
        now = [100.0]
        timeouts = []

        def transport(req, timeout_s):
            timeouts.append(timeout_s)
            if len(timeouts) == 1:
                now[0] += timeout_s
                raise TimeoutError("timed out")
            now[0] += 0.05
            return self._pass_payload(req)

        r = self._run_with_fakes("stop", "--message-file", str(self._clean_message()), "--rule", "unverified-assertion", "--timeout", "0.3", "--deadline", "3", clock=lambda: now[0], transport=transport)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([row["outcome"] for row in self._stop_rows()], ["pass"])
        self.assertEqual(timeouts, [0.3, 0.3])

    def test_retry_a_503_and_a_truncated_body_are_retried_but_a_4xx_and_bad_json_are_not(self):
        msg = self._clean_message()
        for behavior in ("http503_once", "truncated_once", "http429_once"):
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

    def test_busy_service_after_retry_passes_the_reply_and_counts_one_failure(self):
        _StubHandler.behavior = "http429"
        _StubHandler.requests_seen = []
        r = self._run("stop", "--message-file", str(self._clean_message()), "--rule", "unverified-assertion")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), 2)
        self.assertEqual([(row["outcome"], row["error"]) for row in self._stop_rows()],
                         [("error-let-through", "openrouter HTTP 429")])

    def test_retry_deadline_clamps_the_attempt_so_the_run_ends_inside_it(self):
        # With batch_limit=1, rule 1 uses 0.8 s of a 1.2 s deadline, clamping rule 2's attempt to the 0.4 s left (and leaving no time for a retry).
        routing_file = Path(self.env["AGENT_CHECK_ROUTING_FILE"])
        cfg = json.loads(routing_file.read_text(encoding="utf-8"))
        cfg["roles"]["stop"]["batch_limit"] = 1
        routing_file.write_text(json.dumps(cfg), encoding="utf-8")
        now = [100.0]
        timeouts = []

        def transport(req, timeout_s):
            timeouts.append(timeout_s)
            if len(timeouts) == 1:
                now[0] += 0.8
                return self._pass_payload(req)
            now[0] += timeout_s
            raise TimeoutError("timed out")

        r = self._run_with_fakes("stop", "--rule", "unverified-assertion", "--rule", "unverified-assertion", "--message-file", str(self._clean_message()), "--timeout", "1", "--deadline", "1.2", clock=lambda: now[0], transport=transport)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = self._stop_rows()
        self.assertEqual([row["outcome"] for row in rows], ["pass", "error-let-through"])
        self.assertEqual(len(timeouts), 2)
        self.assertAlmostEqual(timeouts[0], 1.0, places=6)
        self.assertAlmostEqual(timeouts[1], 0.4, places=6)
        self.assertAlmostEqual(now[0] - 100.0, 1.2, places=6)

    def test_retry_a_server_that_always_answers_late_gives_one_error_row_and_stops_the_run(self):
        now = [100.0]
        timeouts = []

        def transport(req, timeout_s):
            timeouts.append(timeout_s)
            now[0] += timeout_s
            raise TimeoutError("timed out")

        r = self._run_with_fakes("stop", "--rule", "unverified-assertion", "--message-file", str(self._clean_message()), "--timeout", "0.3", "--deadline", "5", clock=lambda: now[0], transport=transport)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = self._stop_rows()
        self.assertEqual([row["outcome"] for row in rows], ["error-let-through"])
        self.assertEqual(timeouts, [0.3, 0.3], "one try and one retry")

    def test_retry_the_key_lookup_counts_against_the_deadline(self):
        now = [100.0]
        lookups = []
        timeouts = []

        def key_lookup(is_loopback):
            lookups.append(is_loopback)
            now[0] += 1.2
            return "sk-or-v1-test-from-fake-lookup"

        def transport(req, timeout_s):
            timeouts.append(timeout_s)
            now[0] += timeout_s
            raise TimeoutError("timed out")

        env = {**self.env, "OPENROUTER_API_KEY": ""}
        r = self._run_with_fakes(
            "stop", "--message-file", str(self._clean_message()), "--rule", "unverified-assertion", "--timeout", "8", "--deadline", "1.5",
            clock=lambda: now[0], transport=transport, key_lookup=key_lookup, env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(lookups), 1)
        self.assertEqual(self._stop_rows()[-1]["outcome"], "error-let-through")
        self.assertEqual(len(timeouts), 1)
        self.assertAlmostEqual(timeouts[0], 0.3, places=6)
        self.assertAlmostEqual(now[0] - 100.0, 1.5, places=6)

    def test_retry_the_stop_defaults_are_a_20_s_deadline_and_an_8_s_attempt(self):
        r = self._run("stop", "--help")
        self.assertIn("default 8", r.stdout)
        self.assertIn("default 20", r.stdout)
        h = self._run("intent", "--help").stdout
        self.assertIn("--timeout", h)
        self.assertNotIn("--deadline", h)

    def _modes(self):
        out = {}
        for line in self._run("mode", "status").stdout.splitlines():
            name, _, mode = line.partition("\t")
            out[name] = mode
        return out

    def test_mode_default_clears_the_saved_mode_and_logs_a_mode_reset(self):
        modes_file = self.root / "state/modes.json"
        modes_file.parent.mkdir(parents=True, exist_ok=True)
        modes_file.write_text(json.dumps({"intent-preservation": "off", "unverified-assertion": "off", "keep-me": "x"}))
        self.assertEqual(self._modes()["intent-preservation"], "off")
        r = self._run("mode", "intent-preservation", "default")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "reset intent-preservation -> default")
        self.assertEqual(self._modes()["intent-preservation"], "once")
        saved = json.loads(modes_file.read_text())
        self.assertNotIn("intent-preservation", saved)
        self.assertEqual(saved["unverified-assertion"], "off", "another rule's mode is untouched")
        self.assertEqual(saved["keep-me"], "x")
        row = self._action_logs()[-1]
        self.assertEqual((row["action"], row["rule"], row["outcome"], row["mode"]), ("mode", "intent-preservation", "mode-reset", "once"))

    def test_mode_all_default_restores_every_rules_default_and_a_missing_file_is_a_no_op(self):
        self.assertEqual(self._run("mode", "all", "count").returncode, 0)
        self.assertEqual(set(self._modes().values()), {"count"})
        r = self._run("mode", "all", "default")
        self.assertEqual(r.returncode, 0, r.stderr)
        modes = self._modes()
        for rule, spec in self._all_rules().items():
            self.assertEqual(modes[rule], spec.default_mode.value, rule)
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
        ids = [spec.playbook_id for spec in rules.values()]
        self.assertEqual(len(ids), len(set(ids)), "a playbook id is never reused")
        modes = self._modes()  # an empty state dir: the code defaults
        for rule in ("unverified-assertion", "intent-preservation"):
            self.assertEqual(modes[rule], "once", rule)
            self.assertEqual(rules[rule].default_mode.value, "once", rule)
        # The graduation is per rule: a rule that is not listed above still starts in shadow mode.
        self.assertEqual(type(rules["intent-preservation"])("x", "y", "z").default_mode.value, "count")
        self.assertEqual(self._run("mode", "all", "count").returncode, 0)
        self.assertEqual(set(self._modes().values()), {"count"}, "a saved mode beats the default")
        self.assertEqual(self._run("mode", "all", "default").returncode, 0)
        self.assertEqual(self._modes()["unverified-assertion"], "once")
        self.assertEqual(self._modes()["intent-preservation"], "once")

    def test_a_stop_rule_refuses_on_its_default_once_with_no_modes_file(self):
        msg = self.root / "flag.txt"
        msg.write_text("T3 Code doesn't have workflows.")
        r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "g1")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self._action_logs()[-1]["mode"], "once")
        again = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "g1")
        self.assertEqual(again.returncode, 0)
        self.assertEqual(self._action_logs()[-1]["outcome"], "let-through")

    def test_stop_off_threads_skips_listed_session_and_keeps_others_and_unreadable_on(self):
        msg = self.root / "flag-thread.txt"
        msg.write_text("T3 Code doesn't have workflows.")
        off_file = self.root / "agent-check-stop-off-threads"

        def assert_refused_by_classifier(res, reqs_before):
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertGreater(len(_StubHandler.requests_seen), reqs_before)
            self.assertEqual(self._action_logs()[-1]["outcome"], "refused")

        # Missing file: checks stay on and refuse via classifier.
        before = len(_StubHandler.requests_seen)
        r_missing = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so1")
        assert_refused_by_classifier(r_missing, before)

        # Unreadable file (directory path and invalid UTF-8): checks stay on.
        bad_dir = self.root / "not-a-file"
        bad_dir.mkdir()
        before = len(_StubHandler.requests_seen)
        r_dir = self._run(
            "stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so2",
            env={**self.env, "AGENT_CHECK_STOP_OFF_THREADS": str(bad_dir)},
        )
        assert_refused_by_classifier(r_dir, before)

        bad_utf8 = self.root / "bad-utf8"
        bad_utf8.write_bytes(b"\xff\xfe\x00")
        before = len(_StubHandler.requests_seen)
        r_utf8 = self._run(
            "stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so3",
            env={**self.env, "AGENT_CHECK_STOP_OFF_THREADS": str(bad_utf8)},
        )
        assert_refused_by_classifier(r_utf8, before)

        # Listed session skips stop with outcome skipped-off and zero classifier calls; comments and blanks ignored.
        off_file.write_text("# comment line\n\n  thread-test-1  \n# another comment\n", encoding="utf-8")
        before_requests = len(_StubHandler.requests_seen)
        r_listed = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so4")
        self.assertEqual(r_listed.returncode, 0, r_listed.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), before_requests)
        last_row = self._action_logs()[-1]
        self.assertEqual(last_row["action"], "stop")
        self.assertEqual(last_row["mode"], "off")
        self.assertEqual(last_row["outcome"], "skipped-off")
        self.assertEqual(last_row["session"], "thread-test-1")
        self.assertEqual((last_row["attempts"], last_row["retries"]), (0, 0))

        # Listed session skips stop even when routing file is invalid/disabled (no exit 2 send-back).
        bad_routing = self.root / "broken-routing.json"
        bad_routing.write_text("{invalid-json", encoding="utf-8")
        before_bad_routing = len(_StubHandler.requests_seen)
        r_bad_routing = self._run(
            "stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so-bad-route",
            env={**self.env, "AGENT_CHECK_ROUTING_FILE": str(bad_routing)},
        )
        self.assertEqual(r_bad_routing.returncode, 0, r_bad_routing.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), before_bad_routing)
        self.assertEqual(self._action_logs()[-1]["outcome"], "skipped-off")

        # Default path under HOME/.config/agent-harness/agent-check-stop-off-threads works without override env var.
        default_off = self.root / ".config/agent-harness/agent-check-stop-off-threads"
        default_off.parent.mkdir(parents=True, exist_ok=True)
        default_off.write_text("thread-home-1\n", encoding="utf-8")
        env_default = {k: v for k, v in self.env.items() if k != "AGENT_CHECK_STOP_OFF_THREADS"}
        env_default.update({"HOME": str(self.root), "T3CODE_THREAD_ID": "thread-home-1"})
        before_default = len(_StubHandler.requests_seen)
        r_default = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so-home", env=env_default)
        self.assertEqual(r_default.returncode, 0, r_default.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), before_default)
        self.assertEqual(self._action_logs()[-1]["outcome"], "skipped-off")

        # Pre-tool guard still refuses a disallowed command for the same listed chat.
        guard_script = REPO / "dot_local/share/agent-harness/hooks/executable_antigravity_guard.py"
        guard_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pkill -f foo"}},
            "conversationId": "thread-home-1",
        })
        g_res = subprocess.run(
            [sys.executable, "-IB", str(guard_script)],
            input=guard_payload,
            capture_output=True,
            text=True,
            env=env_default,
            timeout=10,
            check=False,
        )
        self.assertEqual(g_res.returncode, 0, g_res.stderr)
        self.assertEqual(json.loads(g_res.stdout).get("decision"), "deny", g_res.stdout)

        # Unlisted session still runs stop and refuses.
        before = len(_StubHandler.requests_seen)
        r_other = self._run(
            "stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", "so5",
            env={**self.env, "T3CODE_THREAD_ID": "thread-other-2"},
        )
        assert_refused_by_classifier(r_other, before)

        # Listed session supplied on stdin (with all session env vars cleared) also skips all stop rules.
        env_no_sess = {k: v for k, v in self.env.items() if k not in ("T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")}
        stdin_payload = json.dumps({"session_id": "thread-test-1", "last_assistant_message": "T3 Code doesn't have workflows."})
        before_stdin = len(_StubHandler.requests_seen)
        r_stdin = self._run("stop", env=env_no_sess, stdin_text=stdin_payload)
        self.assertEqual(r_stdin.returncode, 0, r_stdin.stderr)
        self.assertEqual(len(_StubHandler.requests_seen), before_stdin)
        self.assertEqual(self._action_logs()[-1]["outcome"], "skipped-off")

    def test_engine_run_mode_reset_clears_the_saved_mode_and_logs_one_row_per_rule(self):
        """The `engine` use case itself (the CLI test above goes through it too): it drops the saved key and records the default."""
        import sys

        sys.path.insert(0, str(PKG.parent))
        try:
            from agent_check.adapters.storage import JsonlLogAdapter
            from agent_check.usecases import engine
        finally:
            sys.path.pop(0)
        state_dir = self.root / "engine-state"
        adapter, CheckMode = self._state_adapter(state_dir)
        adapter.set_mode("unverified-assertion", CheckMode.OFF)
        (state_dir / "modes.json").write_text(json.dumps({"intent-preservation": "off", "unverified-assertion": "off", "keep": "x"}))
        log = JsonlLogAdapter(action_log=self.root / "engine-actions.jsonl", guard_log=self.root / "engine-guard.jsonl")
        ids = iter("abcdefghij")
        names = engine.run_mode_reset(
            target="intent-preservation", state=adapter, log=log, now_utc=lambda: "2026-01-01T00:00:00+00:00", new_id=lambda: next(ids), session="s1"
        )
        self.assertEqual(names, ["intent-preservation"])
        self.assertEqual(json.loads((state_dir / "modes.json").read_text()), {"unverified-assertion": "off", "keep": "x"})
        rows = [json.loads(line) for line in (self.root / "engine-actions.jsonl").read_text().splitlines()]
        self.assertEqual([(r["action"], r["rule"], r["outcome"], r["mode"], r["session"]) for r in rows], [("mode", "intent-preservation", "mode-reset", "once", "s1")])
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
        adapter.set_mode("unverified-assertion", CheckMode.OFF)
        modes = state_dir / "modes.json"
        self.assertEqual(json.loads(modes.read_text()), {"unverified-assertion": "off"})
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["modes.json"], "temp file left behind after a good write")

        # A write that fails part-way (the replace step) leaves the old file intact and removes its temp file.
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                adapter.set_mode("unverified-assertion", CheckMode.ALWAYS)
        self.assertEqual(json.loads(modes.read_text()), {"unverified-assertion": "off"})
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["modes.json"], "temp file left behind after a failed write")

        # A reader racing many writers only ever sees a complete, valid file (the old content or a new one, never a half-written one).
        stop = threading.Event()
        bad = []

        def reader():
            while not stop.is_set():
                try:
                    data = json.loads(modes.read_text())
                    if not isinstance(data, dict) or "unverified-assertion" not in data:
                        bad.append(data)
                except (ValueError, OSError) as exc:
                    bad.append(repr(exc))

        t = threading.Thread(target=reader)
        t.start()
        try:
            for i in range(300):
                adapter.set_mode("unverified-assertion", CheckMode.COUNT if i % 2 else CheckMode.OFF)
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


if __name__ == "__main__":
    unittest.main()
