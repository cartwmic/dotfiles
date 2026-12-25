#!/usr/bin/env python3
"""Stage 1 offline conformance, security, routing and recall tests for agent-check."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

import inproc  # noqa: E402
import source_tree  # noqa: E402
from agent_check.adapters.openrouter import (  # noqa: E402
    DEFAULT_API_BASE,
    OpenRouterDecisionAdapter,
    ResponseValidationError,
    is_test_api_key,
    validate_api_base,
)
from agent_check.domain.models import (  # noqa: E402
    APPROVED_MODELS,
    DEFAULT_MODEL,
    QuestionSpec,
    evaluate_bench,
    validate_model,
)
from agent_check.domain.routing import (  # noqa: E402
    default_routing_config,
    parse_routing_config,
)

CLI = REPO / "dot_local/bin/executable_agent-check"
SEED_ROUTING = REPO / "dot_config/private_agent-harness/create_system1-routing.json"


class RoutingSeedTests(unittest.TestCase):
    target = ".config/agent-harness/system1-routing.json"

    def apply_seed(self, scratch):
        path = scratch.home / self.target
        path.parent.mkdir(parents=True, exist_ok=True)
        return scratch.run("apply", "--exclude=scripts,externals", path, text=True)

    def test_personal_seeds_once_and_preserves_a_routing_edit(self):
        scratch = source_tree.ScratchChezmoi("personal")
        path = scratch.home / self.target
        first = self.apply_seed(scratch)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(path.read_bytes(), SEED_ROUTING.read_bytes())

        config = json.loads(path.read_bytes())
        config["roles"]["stop"]["max_latency_ms"] += 1
        edited = (json.dumps(config, indent=2) + "\n").encode()
        path.write_bytes(edited)
        second = self.apply_seed(scratch)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(path.read_bytes(), edited)

    def test_work_and_termux_leave_routing_unmanaged(self):
        for profile in ("axon-work-computer", "termux"):
            with self.subTest(profile=profile):
                scratch = source_tree.ScratchChezmoi(profile)
                result = self.apply_seed(scratch)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not managed", result.stderr)
                self.assertFalse((scratch.home / self.target).exists())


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
        type(self).requests_seen.append({"path": self.path, "body": body})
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
    """Pure tests for routing and benchmark scoring."""

    def test_seed_file_matches_default_config(self):
        raw = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        cfg = parse_routing_config(raw)
        self.assertEqual(cfg, default_routing_config())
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
        mutate(lambda d: d["roles"].pop("intent"))
        mutate(lambda d: d["roles"].update({"extra": base["roles"]["intent"]}))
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
        mutate(lambda d: d["roles"]["stop"]["questions"].pop("quantitative-show-work"))
        mutate(lambda d: d["roles"]["stop"]["questions"]["quantitative-show-work"].update({"instructions": "   "}))
        mutate(
            lambda d: d["roles"]["stop"]["questions"]["quantitative-show-work"].update(
                {"criteria": {"true": "same", "false": "same"}}
            )
        )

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

    def test_stop_uses_edited_route_and_preserves_serial_order(self):
        cfg = json.loads(SEED_ROUTING.read_text())
        stop = cfg["roles"]["stop"]
        stop.update(model="liquid/d1.3-20261210", t_high=0.95)
        stop["questions"]["quantitative-show-work"]["criteria"]["true"] = "Missing arithmetic"
        self.routing_file.write_text(json.dumps(cfg))
        msg = self.root / "reply.txt"
        msg.write_text("FLAG_ALL 3")
        result = self._run("stop", "--message-file", str(msg))
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = [r["body"] for r in _Stage1StubHandler.requests_seen]
        self.assertEqual(len(sent), 1)
        self.assertEqual([r["rule"] for r in self._logs()], list(stop["questions"]))
        self.assertEqual(sent[0]["model"], stop["model"])
        self.assertEqual(
            sent[0]["questions"],
            {qid: {"type": "noul", **question} for qid, question in stop["questions"].items()},
        )

        # With batch_limit=1, the 2 rules run serially in exact order.
        _Stage1StubHandler.requests_seen = []
        stop["batch_limit"] = 1
        self.routing_file.write_text(json.dumps(cfg))
        r_serial = self._run("stop", "--message-file", str(msg))
        self.assertEqual(r_serial.returncode, 0, r_serial.stderr)
        sent_serial = [r["body"] for r in _Stage1StubHandler.requests_seen]
        self.assertEqual(len(sent_serial), 2)
        for request, (qid, question) in zip(sent_serial, stop["questions"].items()):
            self.assertEqual(request["model"], stop["model"])
            self.assertEqual(request["questions"], {qid: {"type": "noul", **question}})

    def test_one_adapter_keeps_its_opener_so_the_tls_certificates_are_loaded_once(self):
        adapter = OpenRouterDecisionAdapter(api_key="test-many", api_base=self.env["OPENROUTER_API_BASE"], allow_loopback=True)
        adapter.classify(DEFAULT_MODEL, "question", "first")
        opener = adapter._opener
        adapter.classify(DEFAULT_MODEL, "question", "second")
        self.assertIsNotNone(opener)
        self.assertIs(adapter._opener, opener)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 2)

    def test_many_requires_matching_identity_and_complete_answers(self):
        adapter = OpenRouterDecisionAdapter(api_key="test-many", api_base=self.env["OPENROUTER_API_BASE"], allow_loopback=True)
        questions = [QuestionSpec("a", "first"), QuestionSpec("b", "second")]
        _Stage1StubHandler.mode = "reverse_keys"
        _Stage1StubHandler.score_map = {"a": 0.1, "b": 0.8}
        verdict = adapter.classify_many(DEFAULT_MODEL, questions, "text")
        self.assertEqual(verdict.returned_model, DEFAULT_MODEL)
        self.assertEqual(verdict.scores, (0.1, 0.8))
        for model, answers in [("__OMIT__", None), ("liquid/d1.3-20261210", None), (DEFAULT_MODEL, {"a": {"noul": 0.1}})]:
            _Stage1StubHandler.override_model = model
            _Stage1StubHandler.override_answers = answers
            with self.assertRaises(ResponseValidationError):
                adapter.classify_many(DEFAULT_MODEL, questions, "text")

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

    def test_decision_requests_scrub_known_secrets_and_preserve_ordinary_text(self):
        adapter = OpenRouterDecisionAdapter(api_key="test-filter", api_base=self.env["OPENROUTER_API_BASE"], allow_loopback=True)
        examples = [
            "github_pat_" + "fake_token", "sk-or-v1-" + "fake", "sk-test-key",
            "prefixsk-" + "fake" * 5, "AKIA" + "TEST" * 4, "ASIA" + "TEST" * 4,
            "bEaReR fake.value==", "op://vault/item/field",
            *[f"gh{kind}_fake123" for kind in "pousr"],
            *[f"xox{kind}-fake-123" for kind in "baprs"],
        ]
        text = " | ".join(examples)
        expected = " | ".join("prefix[REDACTED]" if e.startswith("prefix") else "[REDACTED]" for e in examples)
        ordinary = "The build passed 3 tests.\nNo changes needed."
        self.assertEqual(adapter.classify(DEFAULT_MODEL, "Did it pass?", ordinary).confidence, 0.08)
        self.assertEqual(_Stage1StubHandler.requests_seen[-1]["body"]["state"]["text"], ordinary)
        self.assertEqual(adapter.classify(DEFAULT_MODEL, "Did it pass?", text).confidence, 0.08)
        self.assertEqual(_Stage1StubHandler.requests_seen[-1]["body"]["state"]["text"], expected)
        q = QuestionSpec("check", text, text, text)
        verdict = adapter.classify_many(DEFAULT_MODEL, [q, QuestionSpec("other", "Did it pass?")], text)
        self.assertEqual(verdict.scores, (0.08, 0.08))
        body = _Stage1StubHandler.requests_seen[-1]["body"]
        self.assertEqual(body["state"]["text"], expected)
        self.assertEqual(body["questions"]["check"], {
            "type": "noul", "instructions": expected, "criteria": {"true": expected, "false": expected},
        })

    def test_malformed_replies_redirects_and_identity_drift_are_permanent_errors(self):
        msg = self.root / "bad.txt"
        msg.write_text("FLAG_ALL 3")

        # Redirect is rejected without following or retrying
        _Stage1StubHandler.mode = "redirect"
        _Stage1StubHandler.requests_seen = []
        r_redir = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-redir")
        self.assertEqual(r_redir.returncode, 0)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 1)
        rows_redir = [r for r in self._logs() if r["outcome"] == "error-let-through"]
        self.assertEqual(len(rows_redir), 1)
        self.assertIn("redirect rejected", rows_redir[0]["error"])

        # Missing model, mismatched model, missing key, extra key, bad scores, duplicate JSON keys
        def reply(score=0.9, model=DEFAULT_MODEL, tokens=0, answers=None):
            if answers is None:
                answers = {"unverified-assertion": {"type": "noul", "noul": score}}
            data = {"answers": answers, "usage": {"input_tokens": tokens}}
            if model is not None:
                data["model"] = model
            return json.dumps(data).encode()

        bad_payloads = [
            ("missing_model", reply(model=None, tokens=11)),
            ("mismatch_model", reply(model="nace-ai/drex-max-20261016", tokens=12)),
            ("unsafe_model", reply(model="acct-999/secret-model", tokens=13)),
            ("missing_answer", reply(answers={})),
            ("extra_answer", reply(answers={"unverified-assertion": {"noul": 0.9}, "private-extra": {"noul": 0.1}})),
            ("bool_score", reply(True)),
            ("string_score", reply("0.9")),
            ("nan_score", reply(float("nan"))),
            ("oob_high", reply(1.01)),
            ("oob_low", reply(-0.01)),
            ("dup_key", b'{"model":"liquid/d1.3-ultra-20261130",' + reply()[1:]),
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
                self.assertNotIn("private-extra", json.dumps(row))
                if label == "mismatch_model":
                    self.assertEqual(row["returned_model"], "nace-ai/drex-max-20261016")
                    self.assertEqual(row["input_tokens"], 12)
                if label == "unsafe_model":
                    self.assertTrue(row.get("returned_model_omitted"))
                    self.assertNotIn("acct-999", json.dumps(row))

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

    def test_retried_then_succeeded_stop_and_bench_log_retries_once(self):
        # stop: 1 transient 503 then 200 OK -> 2 HTTP requests for 1 batched 2-rule call; carrier row records attempts/retries/tokens once.
        _Stage1StubHandler.mode = "http503_once"
        _Stage1StubHandler.requests_seen = []
        msg = self.root / "retry-stop.txt"
        msg.write_text("Clean verified message 3.")
        r_stop = self._run("stop", "--message-file", str(msg), "--turn-key", "tk-retry-ok")
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertEqual(len(_Stage1StubHandler.requests_seen), 2)
        stop_rows = [r for r in self._logs() if r["action"] == "stop"]
        self.assertEqual(len(stop_rows), 2)
        self.assertEqual(len({r["invocation_id"] for r in stop_rows}), 1)
        self.assertEqual([r.get("retries") for r in stop_rows], [1, 0])
        self.assertEqual([r.get("attempts") for r in stop_rows], [2, 0])
        self.assertEqual([r["input_tokens"] for r in stop_rows], [120, 0])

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
