#!/usr/bin/env python3
"""Black-box and conformance tests for agent-check (M1/M2)."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
        pass_body = b'{"answers":{"q1":{"type":"noul","noul":0.05}},"usage":{"input_tokens":10,"output_tokens":0}}'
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
                self.wfile.write(b'{"answers":{"q1":{"type":"noul","noul":0.05}},"usage":{"input_tokens":10,"output_tokens":0}}')
            except BrokenPipeError:
                pass
            return

        # Strict OpenRouter TypeSafe System One wire-format check
        assert isinstance(body.get("state"), dict) and "text" in body["state"], f"bad state: {body}"
        q1 = body["questions"]["q1"]
        assert q1.get("type") == "noul" and "instructions" in q1, f"bad question: {q1}"
        text = body["state"]["text"]
        question = q1["instructions"]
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

        resp = json.dumps(
            {
                "answers": {"q1": {"type": "noul", "noul": 0.96 if positive else 0.04}},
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
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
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
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.port}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-secret-value-12345",
            "T3CODE_THREAD_ID": "thread-test-1",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, env=None, stdin_text=None):
        return subprocess.run(
            [str(CLI), *args],
            env=env or self.env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def _action_logs(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def _guard_logs(self):
        p = self.root / "state/guard.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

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
        op_stub.write_text("#!/bin/sh\necho sk-or-v1-from-op-stub\n", encoding="utf-8")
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
        for model in ("liquid/d1.3-ultra", "nace-ai/drex-max", "baseten/elephant-1"):
            r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--model", model)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self._action_logs()[-1]["model"], model)
        bad = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--model", "openai/gpt-5")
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
        self.assertEqual(row["model"], "liquid/d1.3-ultra")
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
            self.assertEqual(out["summary"], f"5 agent-check errors, 2 workflow failures, 1 paused or crashed runs in the last hour (triage: {severity})")
            self.assertEqual(len(_StubHandler.requests_seen), asked, details)
            self.assertTrue(all(r["model"] == "liquid/d1.3-ultra" for r in _StubHandler.requests_seen))
            row = self._action_logs()[-1]
            self.assertEqual((row["action"], row["rule"], row["outcome"]), ("triage", "watchdog-triage", severity))
            self.assertEqual(row["input_tokens"], 120 * asked)

        # It is not a rule: no mode, so the kill switch for every check leaves it running, and an approved model can be chosen
        self.assertEqual(self._run("mode", "all", "off").returncode, 0)
        _StubHandler.requests_seen = []
        res = self._triage(["SIGNAL_REAL"], None, None, "--model", "nace-ai/drex-max")
        self.assertEqual(json.loads(res.stdout)["severity"], "warn")
        self.assertEqual({r["model"] for r in _StubHandler.requests_seen}, {"nace-ai/drex-max"})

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
        # A watchdog scan that found only these signals must not read as "no signals in the last hour".
        extra = {"agentCheckErrors": 0, "planeSyncFailures": 1, "planeSyncStale": 1, "linksExpiring": 2, "missedWakes": 3}
        _StubHandler.requests_seen = []
        res = self._triage(["plane-sync github failed twice in a row"], extra)
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)["summary"]
        for text in ("1 plane-sync sources failing twice in a row", "1 stale plane-sync logs", "2 T3 links within 5 days of expiry", "3 missed scheduled wakes"):
            self.assertIn(text, summary)
        self.assertNotIn("no signals", summary)
        sent = _StubHandler.requests_seen[0]["state"]["text"]
        self.assertIn("plane-sync sources failing twice in a row: 1", sent)
        self.assertIn("plane-sync github failed twice in a row", sent)
        self.assertIn("missed scheduled wakes: 3", sent)

    def test_triage_still_takes_an_older_watchdogs_input_without_the_new_counts(self):
        res = self._triage(["x"], {"agentCheckErrors": 5})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["summary"].split(" in the last hour")[0], "5 agent-check errors")

    def test_triage_refuses_a_bad_new_count(self):
        for key in ("planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes"):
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
        self.assertNotIn("vouch", status)
        # A mode set under the new name wins over the old key.
        self.assertEqual(self._run("mode", "claim-check", "always").returncode, 0)
        self.assertEqual(self._run(*self._claim_check_files("c", "POSITIVE_CASE")).returncode, 2)

    def test_every_stop_rule_has_a_balanced_gold_set_that_bench_accepts(self):
        """Each Stop rule and intent-preservation ship gold/<rule>.jsonl: well-formed rows, >=40 positives and >=40 negatives, no duplicates, and bench reads it."""
        stop_rules = sorted(self._stop_rule_names())
        self.assertEqual(stop_rules, ["quantitative-show-work", "unlinked-report", "unverified-assertion"])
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
        # Each answer takes 0.8 s. --timeout 1 alone would let all three rules finish (2.4 s); --deadline 2 leaves rule 3 about 0.4 s.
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
        op_stub.write_text("#!/bin/sh\nsleep 1.2\necho sk-or-v1-from-slow-stub\n", encoding="utf-8")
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
        # The graduation is per rule: a rule that is not listed above still starts in shadow mode.
        self.assertEqual(type(rules["claim-check"])("x", "y", "z").default_mode.value, "count")
        self.assertEqual(self._run("mode", "all", "count").returncode, 0)
        self.assertEqual(set(self._modes().values()), {"count"}, "a saved mode beats the default")
        self.assertEqual(self._run("mode", "all", "default").returncode, 0)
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


if __name__ == "__main__":
    unittest.main()
