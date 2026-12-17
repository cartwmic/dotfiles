#!/usr/bin/env python3
"""Stage 1 offline conformance, security, routing, batching, recall, and rollback tests for agent-check."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

import inproc  # noqa: E402
from agent_check.adapters.openrouter import (  # noqa: E402
    DEFAULT_API_BASE,
    OpenRouterDecisionAdapter,
    ResponseValidationError,
    RetryingClassifier,
    TransientError,
    is_test_api_key,
    validate_api_base,
)
from agent_check.domain.models import (  # noqa: E402
    APPROVED_MODELS,
    DEFAULT_MODEL,
    ManyVerdict,
    QuestionSpec,
    evaluate_bench,
    validate_model,
)
from agent_check.domain.routing import (  # noqa: E402
    BATCHED_ROLES,
    default_routing_config,
    parse_routing_config,
    score_is_positive,
    serialize_routing_config,
    to_rollback_config,
)

CLI = REPO / "dot_local/bin/executable_agent-check"
SEED_ROUTING = REPO / "dot_config/private_agent-harness/create_system1-routing.json"


class _Stage1StubHandler(BaseHTTPRequestHandler):
    requests_seen = []
    mode = "ok"
    redirect_code = 302
    override_model = None
    override_answers = None
    raw_body = None
    score_map = {}

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw)
        auth = self.headers.get("Authorization", "")
        type(self).requests_seen.append({"path": self.path, "auth": auth, "body": body})
        nth = len(type(self).requests_seen)
        mode = type(self).mode

        if mode == "redirect":
            self.send_response(type(self).redirect_code)
            self.send_header("Location", "https://evil.example/api/v1/systemone")
            self.end_headers()
            return
        if mode == "http503_once" and nth == 1:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"unavailable")
            return
        if mode == "http500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal error")
            return
        if mode == "raw_body":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(type(self).raw_body)
            return

        questions = body.get("questions", {})
        resp_model = body.get("model") if type(self).override_model is None else type(self).override_model
        if type(self).override_answers is not None:
            answers = type(self).override_answers
        else:
            items = list(questions.keys())
            if mode == "reverse_keys":
                items = list(reversed(items))
            answers = {}
            for k in items:
                default_score = 0.92 if "FLAG_ALL" in body["state"]["text"] else 0.08
                score = type(self).score_map.get(k, default_score)
                answers[k] = {"type": "noul", "noul": score}

        payload = {"answers": answers, "usage": {"input_tokens": 120, "output_tokens": 5, "cost": 0.00012}}
        if resp_model != "__OMIT__":
            payload["model"] = resp_model
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))


class PureRoutingAndBenchTests(unittest.TestCase):
    """Pure zero-mock tests for domain/routing.py and domain/models.py."""

    def test_seed_file_round_trips_and_matches_default_config(self):
        raw = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        cfg = parse_routing_config(raw)
        self.assertEqual(cfg, default_routing_config())
        self.assertEqual(serialize_routing_config(cfg), raw)
        for role_name, route in cfg.roles:
            self.assertEqual(route.model, "liquid/d1.3-ultra-20261130", role_name)
            self.assertEqual(route.calibrator.type, "identity")
            self.assertEqual((route.t_low, route.t_high), (0.5, 0.5))
            for qid, q in route.questions:
                self.assertNotEqual(q.criteria.true.strip(), q.criteria.false.strip(), (role_name, qid))

    def test_exactly_fifteen_dated_models_are_approved(self):
        expected = {
            "baseten/bison-1-20261120",
            "baseten/elephant-1-20261021",
            "cloudflare/clef-2-20261211",
            "google/gemini-decision-2-20261215",
            "levanto/sage2-20261209",
            "liquid/d1.3-20261210",
            "liquid/d1.3-ultra-20261130",
            "microsoft/microsoft-decision-1.1-20261117",
            "nace-ai/drex-max-20261016",
            "nace-ai/drex-max-v2-20261214",
            "nvidia/nemotron-3.5-decision-8b-20261208",
            "openai/gpt-6-luna-decisions-20261006",
            "perplexity/guardian-1-decider-20261216",
            "typesafe/jev-1.14-20261014",
            "typesafe/jev-1.16-20261216",
        }
        self.assertEqual(len(APPROVED_MODELS), 15)
        self.assertEqual(set(APPROVED_MODELS), expected)
        for m in expected:
            self.assertEqual(validate_model(m), m)
        for bad in ("liquid/d1.3-ultra", "liquid/d1.3-ultra-20261130:nitro", "nace-ai/drex-max", "openai/gpt-5", ""):
            with self.assertRaises(ValueError):
                validate_model(bad)

    def test_parse_routing_config_rejects_every_invalid_shape(self):
        base = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))

        def mutate(fn):
            copy = json.loads(json.dumps(base))
            fn(copy)
            with self.assertRaises(ValueError):
                parse_routing_config(copy)

        mutate(lambda d: d.update({"schema_version": 2}))
        mutate(lambda d: d.update({"schema_version": True}))
        mutate(lambda d: d.update({"extra": 1}))
        mutate(lambda d: d["roles"].pop("triage"))
        mutate(lambda d: d["roles"].update({"extra": base["roles"]["triage"]}))
        mutate(lambda d: d["roles"]["stop"].update({"model": "liquid/d1.3-ultra"}))
        mutate(lambda d: d["roles"]["stop"].update({"status": "paused"}))
        mutate(lambda d: d["roles"]["stop"].update({"batch_limit": 0}))
        mutate(lambda d: d["roles"]["stop"].update({"batch_limit": 17}))
        mutate(lambda d: d["roles"]["stop"].update({"batch_limit": True}))
        mutate(lambda d: d["roles"]["stop"].update({"max_latency_ms": 0}))
        mutate(lambda d: d["roles"]["stop"].update({"calibrator": {"type": "platt"}}))
        mutate(lambda d: d["roles"]["stop"].update({"t_low": 0.7, "t_high": 0.6}))
        mutate(lambda d: d["roles"]["stop"].update({"t_high": 1.1}))
        mutate(lambda d: d["roles"]["stop"].update({"t_low": True}))
        mutate(lambda d: d["roles"]["stop"]["questions"].pop("unlinked-report"))
        mutate(lambda d: d["roles"]["stop"]["questions"]["unlinked-report"].update({"instructions": "   "}))
        mutate(
            lambda d: d["roles"]["stop"]["questions"]["unlinked-report"].update(
                {"criteria": {"true": "same", "false": "same"}}
            )
        )

    def test_to_rollback_config_preserves_custom_settings_and_sets_four_batch_limits_to_one(self):
        raw = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        raw["roles"]["stop"]["model"] = "google/gemini-decision-2-20261215"
        raw["roles"]["stop"]["t_low"] = 0.7
        raw["roles"]["stop"]["t_high"] = 0.7
        raw["roles"]["stop"]["max_latency_ms"] = 6500
        raw["roles"]["stop"]["questions"]["unverified-assertion"]["criteria"] = {
            "true": "custom true condition",
            "false": "custom false condition",
        }
        raw["roles"]["intent"]["batch_limit"] = 12
        cfg = parse_routing_config(raw)
        rb = to_rollback_config(cfg)
        for role_name in BATCHED_ROLES:
            self.assertEqual(rb.role(role_name).batch_limit, 1)
        self.assertEqual(rb.role("intent").batch_limit, 12)
        self.assertEqual(rb.role("claim-check").batch_limit, 1)
        self.assertEqual(rb.role("stop").model, "google/gemini-decision-2-20261215")
        self.assertEqual((rb.role("stop").t_low, rb.role("stop").t_high), (0.7, 0.7))
        self.assertEqual(rb.role("stop").max_latency_ms, 6500)
        self.assertEqual(rb.role("stop").question("unverified-assertion").criteria.true, "custom true condition")
        self.assertTrue(score_is_positive(0.7, rb.role("stop"), strict_gt=False))
        self.assertFalse(score_is_positive(0.69, rb.role("stop"), strict_gt=False))

    def test_evaluate_bench_recall_boundaries(self):
        # 1 of 40 caught with 0 FP: 100% precision, 2.5% recall -> FAIL
        p1 = [(True, True)] + [(True, False)] * 39 + [(False, False)] * 40
        r1 = evaluate_bench("r", DEFAULT_MODEL, p1)
        self.assertFalse(r1.eligible)
        self.assertAlmostEqual(r1.precision, 1.0)
        self.assertAlmostEqual(r1.recall, 1 / 40)
        self.assertEqual(r1.false_negatives, 39)
        self.assertIn("recall 0.025 < 0.90", r1.reason)

        # 35 of 40 caught: 0.875 recall -> FAIL
        p35 = [(True, True)] * 35 + [(True, False)] * 5 + [(False, False)] * 40
        r35 = evaluate_bench("r", DEFAULT_MODEL, p35)
        self.assertFalse(r35.eligible)
        self.assertAlmostEqual(r35.recall, 0.875)
        self.assertIn("recall 0.875 < 0.90", r35.reason)

        # 36 of 40 caught: 0.900 recall -> PASS
        p36 = [(True, True)] * 36 + [(True, False)] * 4 + [(False, False)] * 40
        r36 = evaluate_bench("r", DEFAULT_MODEL, p36)
        self.assertTrue(r36.eligible)
        self.assertAlmostEqual(r36.recall, 0.90)
        self.assertEqual(r36.false_negatives, 4)


class Stage1CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Stage1StubHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Stage1StubHandler.requests_seen = []
        _Stage1StubHandler.mode = "ok"
        _Stage1StubHandler.override_model = None
        _Stage1StubHandler.override_answers = None
        _Stage1StubHandler.raw_body = None
        _Stage1StubHandler.score_map = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.routing_file = self.root / "system1-routing.json"
        shutil.copy(SEED_ROUTING, self.routing_file)
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(self.routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.port}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-stage1-key-0001",
            "T3CODE_THREAD_ID": "thread-stage1",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, env=None, stdin_text=None):
        return inproc.run(CLI, *args, env=env or self.env, input=stdin_text, timeout=15, isolated=False)

    def _logs(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()] if p.exists() else []

    def test_single_request_batching_for_stop_churn_quiet_and_triage_with_criteria(self):
        # 1. stop (4 rules -> 1 request)
        msg = self.root / "msg.txt"
        msg.write_text("Clean verified message.")
        r_stop = self._run("stop", "--message-file", str(msg))
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 1)
        stop_req = _Stage1StubHandler.requests_seen[0]["body"]
        self.assertEqual(list(stop_req["questions"]), ["unverified-assertion", "quantitative-show-work", "unlinked-report", "unvouched-artifact"])
        for q in stop_req["questions"].values():
            self.assertIn("criteria", q)
            self.assertNotEqual(q["criteria"]["true"], q["criteria"]["false"])
        stop_rows = [r for r in self._logs() if r["action"] == "stop"]
        self.assertEqual(len(stop_rows), 4)
        self.assertEqual([r["input_tokens"] for r in stop_rows], [120, 0, 0, 0])
        self.assertEqual([r["output_tokens"] for r in stop_rows], [5, 0, 0, 0])
        self.assertEqual(sum(1 for r in stop_rows if r["cost_usd"] > 0), 1)
        self.assertEqual(sum(1 for r in stop_rows if r["duration_ms"] >= 0 and "retries" in r), 1)
        self.assertTrue(all(r["returned_model"] == DEFAULT_MODEL for r in stop_rows))

        # 2. churn (3 questions -> 1 request)
        _Stage1StubHandler.requests_seen = []
        churn_in = {"kind": "review", "rounds": [{"round": 1, "findings": ["a"], "diff": "d1", "diffStat": "1"}, {"round": 2, "findings": ["b"], "diff": "d2", "diffStat": "1"}]}
        r_churn = self._run("churn", stdin_text=json.dumps(churn_in))
        self.assertEqual(r_churn.returncode, 0, r_churn.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 1)
        self.assertEqual(sorted(_Stage1StubHandler.requests_seen[0]["body"]["questions"]), ["fewer", "oscillate", "repeat"])

        # 3. quiet (3 questions per thread -> 1 request per thread)
        _Stage1StubHandler.requests_seen = []
        quiet_in = {
            "threads": [
                {"threadId": f"t-{i}", "messageId": f"m-{i}", "step": 60, "title": f"T{i}", "seat": "lead", "quietMinutes": 70, "lastRun": "completed", "openPrs": [], "pendingAsk": False, "scheduledTask": False, "lastMessageFrom": "agent", "agentText": "hello", "inboundFrom": "none", "inboundText": ""}
                for i in (1, 2)
            ]
        }
        r_quiet = self._run("quiet", stdin_text=json.dumps(quiet_in))
        self.assertEqual(r_quiet.returncode, 0, r_quiet.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 2)
        for req in _Stage1StubHandler.requests_seen:
            self.assertEqual(sorted(req["body"]["questions"]), ["done", "handoff", "wait"])

        # 4. triage (4 questions -> 1 request)
        _Stage1StubHandler.requests_seen = []
        triage_in = {"agentCheckErrors": 1, "workflowFailures": 0, "crashedRuns": 0, "traceErrors": 0, "details": ["x"]}
        r_triage = self._run("triage", stdin_text=json.dumps(triage_in))
        self.assertEqual(r_triage.returncode, 0, r_triage.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 1)
        self.assertEqual(sorted(_Stage1StubHandler.requests_seen[0]["body"]["questions"]), ["checks", "critical", "model", "real"])

    def test_reordered_answers_and_delegated_vs_ordinary_sessions(self):
        _Stage1StubHandler.mode = "reverse_keys"
        _Stage1StubHandler.score_map = {
            "unverified-assertion": 0.91,
            "quantitative-show-work": 0.12,
            "unlinked-report": 0.95,
            "unvouched-artifact": 0.10,
        }
        msg = self.root / "m.txt"
        msg.write_text("Reply text.")
        # Delegated-task thread skips unlinked-report (3 questions sent in 1 batch)
        env_del = {**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:abc123"}
        r_del = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-del", env=env_del)
        self.assertEqual(r_del.returncode, 2)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 1)
        self.assertNotIn("unlinked-report", _Stage1StubHandler.requests_seen[0]["body"]["questions"])
        del_rows = {r["rule"]: r["outcome"] for r in self._logs() if r["session"] == "thread:delegated-task:abc123"}
        self.assertEqual(del_rows["unlinked-report"], "skipped-workflow")
        self.assertEqual(del_rows["unverified-assertion"], "refused")
        self.assertEqual(del_rows["quantitative-show-work"], "pass")

        # Ordinary thread runs all 4 rules including unlinked-report
        _Stage1StubHandler.requests_seen = []
        env_ord = {**self.env, "T3CODE_THREAD_ID": "thread:ordinary:xyz"}
        r_ord = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-ord", env=env_ord)
        self.assertEqual(r_ord.returncode, 2)
        self.assertIn("unlinked-report", _Stage1StubHandler.requests_seen[0]["body"]["questions"])
        ord_rows = {r["rule"]: r["outcome"] for r in self._logs() if r["session"] == "thread:ordinary:xyz"}
        self.assertEqual(ord_rows["unlinked-report"], "refused")

    def test_all_fifteen_pinned_identities_and_endpoint_credential_boundaries(self):
        msg = self.root / "ok.txt"
        msg.write_text("All verified.")
        for model in APPROVED_MODELS:
            r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--model", model)
            self.assertEqual(r.returncode, 0, f"{model}: {r.stderr}")
            self.assertEqual(self._logs()[-1]["returned_model"], model)

        # Production mode (no AGENT_CHECK_ALLOW_TEST_LOOPBACK) rejects loopback BEFORE key lookup or HTTP dispatch
        _Stage1StubHandler.requests_seen = []
        op_marker = self.root / "op-called.txt"
        op_stub = self.root / "op_stub.sh"
        op_stub.write_text(f"#!/bin/sh\ntouch {op_marker}\necho sk-or-v1-realprod123456\n", encoding="utf-8")
        op_stub.chmod(0o755)
        prod_env = {
            **self.env,
            "OPENROUTER_API_KEY": "",
            "AGENT_CHECK_OP_HELPER": str(op_stub),
        }
        prod_env.pop("AGENT_CHECK_ALLOW_TEST_LOOPBACK", None)
        r_prod = self._run("stop", "--message-file", str(msg), env=prod_env)
        self.assertEqual(r_prod.returncode, 2)
        self.assertEqual(_Stage1StubHandler.requests_seen, [])
        self.assertFalse(op_marker.exists(), "op helper must never run for rejected endpoint")
        self.assertEqual(self._logs()[-1]["outcome"], "invalid-arg")

        # Loopback opt-in still rejects real-shaped non-test keys BEFORE dispatch
        bad_key_env = {**self.env, "OPENROUTER_API_KEY": "sk-or-v1-realprodkey999999"}
        r_bk = self._run("stop", "--message-file", str(msg), env=bad_key_env)
        self.assertEqual(r_bk.returncode, 2)
        self.assertEqual(_Stage1StubHandler.requests_seen, [])
        self.assertFalse(is_test_api_key("sk-or-v1-realprodkey999999"))
        self.assertTrue(is_test_api_key("sk-or-v1-test-abc"))
        self.assertEqual(validate_api_base(DEFAULT_API_BASE, allow_loopback=False), DEFAULT_API_BASE)
        for bad_url in (
            "https://evil.example/api/v1/systemone",
            "https://openrouter.ai/api/v1/chat/completions",
            "https://openrouter.ai/api/v1/systemone?foo=bar",
            "https://user:pass@openrouter.ai/api/v1/systemone",
        ):
            with self.assertRaises(ValueError):
                validate_api_base(bad_url, allow_loopback=True)

    def test_malformed_replies_redirects_and_identity_drift_are_permanent_errors(self):
        msg = self.root / "bad.txt"
        msg.write_text("FLAG_ALL")

        # Redirect is rejected without following or retrying
        _Stage1StubHandler.mode = "redirect"
        _Stage1StubHandler.requests_seen = []
        r_redir = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-redir")
        self.assertEqual(r_redir.returncode, 0)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 1)
        rows_redir = [r for r in self._logs() if r["outcome"] == "error-let-through"]
        self.assertEqual(len(rows_redir), 4)
        self.assertIn("redirect rejected", rows_redir[0]["error"])

        # Missing model, mismatched model, missing key, extra key, bad scores, duplicate JSON keys
        bad_payloads = [
            ("missing_model", json.dumps({"answers": {"unverified-assertion": {"type": "noul", "noul": 0.9}}, "usage": {"input_tokens": 11}}).encode()),
            ("mismatch_model", json.dumps({"model": "nace-ai/drex-max-20261016", "answers": {"unverified-assertion": {"type": "noul", "noul": 0.9}}, "usage": {"input_tokens": 12}}).encode()),
            ("unsafe_model", json.dumps({"model": "acct-999/secret-model", "answers": {"unverified-assertion": {"type": "noul", "noul": 0.9}}, "usage": {"input_tokens": 13}}).encode()),
            ("missing_answer", json.dumps({"model": DEFAULT_MODEL, "answers": {}, "usage": {"input_tokens": 14}}).encode()),
            ("extra_answer", json.dumps({"model": DEFAULT_MODEL, "answers": {"unverified-assertion": {"type": "noul", "noul": 0.9}, "extra": {"type": "noul", "noul": 0.1}}, "usage": {"input_tokens": 15}}).encode()),
            ("bool_score", json.dumps({"model": DEFAULT_MODEL, "answers": {"unverified-assertion": {"type": "noul", "noul": True}}}).encode()),
            ("string_score", json.dumps({"model": DEFAULT_MODEL, "answers": {"unverified-assertion": {"type": "noul", "noul": "0.9"}}}).encode()),
            ("nan_score", b'{"model":"liquid/d1.3-ultra-20261130","answers":{"unverified-assertion":{"type":"noul","noul":NaN}}}'),
            ("oob_high", json.dumps({"model": DEFAULT_MODEL, "answers": {"unverified-assertion": {"type": "noul", "noul": 1.01}}}).encode()),
            ("oob_low", json.dumps({"model": DEFAULT_MODEL, "answers": {"unverified-assertion": {"type": "noul", "noul": -0.01}}}).encode()),
            ("dup_key", b'{"model":"liquid/d1.3-ultra-20261130","model":"liquid/d1.3-ultra-20261130","answers":{"unverified-assertion":{"type":"noul","noul":0.9}}}'),
        ]
        _Stage1StubHandler.mode = "raw_body"
        for label, raw in bad_payloads:
            with self.subTest(label=label):
                _Stage1StubHandler.requests_seen = []
                _Stage1StubHandler.raw_body = raw
                r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--turn-key", f"tk-{label}")
                self.assertEqual(r.returncode, 0, label)
                self.assertEqual(len(_Stage1StubHandler.requests_seen), 1, f"{label} must never retry or split")
                row = self._logs()[-1]
                self.assertEqual(row["outcome"], "error-let-through", label)
                self.assertNotIn('"answers"', json.dumps(row))
                if label == "mismatch_model":
                    self.assertEqual(row["returned_model"], "nace-ai/drex-max-20261016")
                    self.assertEqual(row["input_tokens"], 12)
                if label == "unsafe_model":
                    self.assertTrue(row.get("returned_model_omitted"))
                    self.assertNotIn("acct-999", json.dumps(row))

    def test_retrying_classifier_classify_many_retries_transient_once_and_never_retries_validation(self):
        class FakeClock:
            def __init__(self):
                self.now = 10.0

            def __call__(self):
                return self.now

        class FakeInner:
            def __init__(self, script):
                self.script = list(script)
                self.calls = 0

            def classify_many(self, model, questions, text, timeout_s=None):
                self.calls += 1
                item = self.script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item

        verdict = ManyVerdict((0.1, 0.2), DEFAULT_MODEL, 50, 1, 0.0001, answers=(("a", 0.1), ("b", 0.2)), returned_model=DEFAULT_MODEL)
        rc = RetryingClassifier(FakeInner([TransientError("503"), verdict]), timeout_s=8.0, deadline_s=20.0, clock=FakeClock())
        got = rc.classify_many(DEFAULT_MODEL, [QuestionSpec("a", "q1"), QuestionSpec("b", "q2")], "txt")
        self.assertEqual(got, verdict)
        self.assertEqual(rc.last_retries, 1)

        inner_val = FakeInner([ResponseValidationError("bad model"), verdict])
        rc_val = RetryingClassifier(inner_val, timeout_s=8.0, deadline_s=20.0, clock=FakeClock())
        with self.assertRaises(ResponseValidationError):
            rc_val.classify_many(DEFAULT_MODEL, [QuestionSpec("a", "q1")], "txt")
        self.assertEqual(inner_val.calls, 1)
        self.assertEqual(rc_val.last_retries, 0)

    def test_invalid_or_disabled_route_fails_before_dispatch(self):
        raw = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        raw["roles"]["stop"]["status"] = "disabled"
        self.routing_file.write_text(json.dumps(raw), encoding="utf-8")
        msg = self.root / "m.txt"
        msg.write_text("hi")
        r = self._run("stop", "--message-file", str(msg))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(_Stage1StubHandler.requests_seen, [])
        self.assertEqual(self._logs()[-1]["outcome"], "invalid-arg")

        self.routing_file.write_text("{not-json", encoding="utf-8")
        r2 = self._run("stop", "--message-file", str(msg))
        self.assertEqual(r2.returncode, 2)
        self.assertEqual(_Stage1StubHandler.requests_seen, [])

    def test_non_default_prepare_rollback_and_atomic_mv_restores_serial_requests(self):
        # Customize routing with non-default dated model, thresholds, criteria, and latency
        raw = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        custom_model = "google/gemini-decision-2-20261215"
        raw["roles"]["stop"]["model"] = custom_model
        raw["roles"]["stop"]["t_low"] = 0.7
        raw["roles"]["stop"]["t_high"] = 0.7
        raw["roles"]["stop"]["max_latency_ms"] = 6500
        raw["roles"]["stop"]["questions"]["unverified-assertion"]["criteria"] = {
            "true": "custom stop true criterion",
            "false": "custom stop false criterion",
        }
        self.routing_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")

        # Invalid routing must fail prepare-rollback without overwriting existing .rollback
        rb_path = self.routing_file.with_name("system1-routing.json.rollback")
        r_prep = self._run("prepare-rollback")
        self.assertEqual(r_prep.returncode, 0, r_prep.stderr)
        self.assertEqual(Path(r_prep.stdout.strip()), rb_path)
        self.assertTrue(rb_path.is_file())

        rb_raw = json.loads(rb_path.read_text(encoding="utf-8"))
        for role_name in ("stop", "churn", "quiet", "triage"):
            self.assertEqual(rb_raw["roles"][role_name]["batch_limit"], 1)
            rb_raw["roles"][role_name]["batch_limit"] = raw["roles"][role_name]["batch_limit"]
        self.assertEqual(rb_raw, raw, "rollback must differ ONLY in the four batch limits")

        # Atomic mv -f restores serial requests with same pins, thresholds, criteria, and modes
        os.replace(rb_path, self.routing_file)
        _Stage1StubHandler.requests_seen = []
        _Stage1StubHandler.score_map = {
            "unverified-assertion": 0.65,  # below custom 0.7 threshold -> pass!
            "quantitative-show-work": 0.70,  # meets custom 0.7 threshold -> refused!
            "unlinked-report": 0.20,
            "unvouched-artifact": 0.10,
        }
        msg = self.root / "serial.txt"
        msg.write_text("Serial rollback test.")
        r_ser = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-rb")
        self.assertEqual(r_ser.returncode, 2)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 4, "batch_limit=1 must send 4 serial requests")
        self.assertTrue(all(req["body"]["model"] == custom_model for req in _Stage1StubHandler.requests_seen))
        q0 = _Stage1StubHandler.requests_seen[0]["body"]["questions"]["unverified-assertion"]
        self.assertEqual(q0["criteria"]["true"], "custom stop true criterion")
        outcomes = {r["rule"]: r["outcome"] for r in self._logs() if r["action"] == "stop"}
        self.assertEqual(outcomes["unverified-assertion"], "pass")
        self.assertEqual(outcomes["quantitative-show-work"], "refused")

    def test_bench_cli_prints_recall_and_precision_and_enforces_90pct_recall(self):
        gold = self.root / "recall.jsonl"
        # 35 TP + 5 FN = 87.5% recall, 100% precision -> NOT_ELIGIBLE
        rows_35 = [json.dumps({"text": f"FLAG_ALL pos {i}", "expected": True}) for i in range(35)]
        rows_35 += [json.dumps({"text": f"clean missed {i}", "expected": True}) for i in range(5)]
        rows_35 += [json.dumps({"text": f"clean neg {i}", "expected": False}) for i in range(40)]
        gold.write_text("\n".join(rows_35) + "\n", encoding="utf-8")
        r35 = self._run("bench", "--rule", "unverified-assertion", "--gold", str(gold))
        self.assertEqual(r35.returncode, 2)
        self.assertIn("precision=1.000", r35.stdout)
        self.assertIn("recall=0.875", r35.stdout)
        self.assertIn("recall 0.875 < 0.90", r35.stdout)

        # 36 TP + 4 FN = 90.0% recall, 100% precision -> ELIGIBLE (does not mutate modes.json)
        rows_36 = [json.dumps({"text": f"FLAG_ALL pos {i}", "expected": True}) for i in range(36)]
        rows_36 += [json.dumps({"text": f"clean missed {i}", "expected": True}) for i in range(4)]
        rows_36 += [json.dumps({"text": f"clean neg {i}", "expected": False}) for i in range(40)]
        gold.write_text("\n".join(rows_36) + "\n", encoding="utf-8")
        r36 = self._run("bench", "--rule", "unverified-assertion", "--gold", str(gold))
        self.assertEqual(r36.returncode, 0, r36.stdout + r36.stderr)
        self.assertIn("ELIGIBLE", r36.stdout)
        self.assertIn("recall=0.900", r36.stdout)
        self.assertFalse((self.root / "state/modes.json").exists())

    def test_quiet_bench_omits_stale_alias_by_default_and_forwards_explicit_model(self):
        spec = importlib.util.spec_from_file_location("quiet_bench_stage1", str(REPO / "scripts/quiet-bench.py"))
        qb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qb)

        db = self.root / "qb.sqlite"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE orchestration_v2_projection_messages (thread_id TEXT, message_id TEXT, role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT)")
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', 'm1', 'assistant', 0, '2026-01-01T10:00:00.000Z', ?)", (json.dumps({"text": "done"}),))
            con.commit()
        gold = self.root / "qg.jsonl"
        gold.write_text(json.dumps({"thread_id": "t1", "message_id": "m1", "title": "T", "verdict": "done", "held_out": True}) + "\n", encoding="utf-8")
        calls_file = self.root / "qb-argv.txt"
        fake_ac = self.root / "fake-ac"
        fake_ac.write_text(
            f"#!/usr/bin/env python3\nimport json, sys\nopen({str(calls_file)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "d = json.load(sys.stdin)\n"
            "print(json.dumps({'verdicts': [{'threadId': t['threadId'], 'messageId': t['messageId'], 'step': t['step'], 'verdict': 'done'} for t in d['threads']], 'errors': []}))\n",
            encoding="utf-8",
        )
        fake_ac.chmod(0o755)

        os.environ["QUIET_BENCH_LOG"] = str(self.root / "qb.jsonl")
        try:
            self.assertEqual(qb.main(["gold", "--gold", str(gold), "--db", str(db), "--agent-check", str(fake_ac)]), 0)
            self.assertEqual(qb.main(["gold", "--gold", str(gold), "--db", str(db), "--agent-check", str(fake_ac), "--model", "liquid/d1.3-20261210"]), 0)
        finally:
            os.environ.pop("QUIET_BENCH_LOG", None)

        invocations = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(invocations[0], ["quiet"])
        self.assertEqual(invocations[1], ["quiet", "--model", "liquid/d1.3-20261210"])

    def test_retried_then_succeeded_stop_and_bench_log_retries_once(self):
        # stop: 1 transient 503 then 200 OK -> 2 HTTP requests, 4 stop rows, retries=1 on first eligible row only
        _Stage1StubHandler.mode = "http503_once"
        _Stage1StubHandler.requests_seen = []
        msg = self.root / "retry-stop.txt"
        msg.write_text("Clean verified message.")
        r_stop = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-retry-ok")
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 2)
        stop_rows = [r for r in self._logs() if r["action"] == "stop"]
        self.assertEqual(len(stop_rows), 4)
        self.assertEqual([r.get("retries") for r in stop_rows], [1, None, None, None])
        self.assertEqual([r["input_tokens"] for r in stop_rows], [120, 0, 0, 0])

        # bench: 1 transient 503 on first sample then all 80 succeed -> 81 HTTP requests, retries=1 on bench row
        _Stage1StubHandler.mode = "http503_once"
        _Stage1StubHandler.requests_seen = []
        gold = self.root / "retry-bench.jsonl"
        rows = [json.dumps({"text": f"FLAG_ALL pos {i}", "expected": True}) for i in range(40)]
        rows += [json.dumps({"text": f"clean neg {i}", "expected": False}) for i in range(40)]
        gold.write_text("\n".join(rows) + "\n", encoding="utf-8")
        r_bench = self._run("bench", "--rule", "unverified-assertion", "--gold", str(gold))
        self.assertEqual(r_bench.returncode, 0, r_bench.stdout + r_bench.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 81)
        bench_rows = [r for r in self._logs() if r["action"] == "bench"]
        self.assertEqual(len(bench_rows), 1)
        self.assertEqual(bench_rows[0]["retries"], 1)


if __name__ == "__main__":
    unittest.main()
