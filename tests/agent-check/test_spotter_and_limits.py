#!/usr/bin/env python3
"""Offline pure and loopback regression tests for model limits, preflight over-limit, spotter, and encode_delivered removal."""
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
from agent_check.adapters.openrouter import OpenRouterDecisionAdapter, RetryingClassifier  # noqa: E402
from agent_check.domain import models as m  # noqa: E402
from agent_check.domain.routing import (  # noqa: E402
    default_routing_config,
    parse_routing_config,
    routing_config_to_dict,
    with_serial_rollback_limits,
)
from agent_check.usecases import engine as eng  # noqa: E402

CLI = REPO / "dot_local/bin/executable_agent-check"
SEED_ROUTING = REPO / "dot_config/private_agent-harness/create_system1-routing.json"


class ChangedTextTests(unittest.TestCase):
    def test_lists_survive_but_patch_context_and_edits_do_not(self):
        prose = "---\n- First finding\n  + Next action\n"
        for header in ("diff --git a/x b/x", "@@ -1 +1 @@", "*** Begin Patch", "--- a/x\n+++ b/x"):
            with self.subTest(header=header):
                text = prose + header + "\n context\n- removed\n+ added"
                self.assertEqual(m.omit_changed_text(text), prose + "[change omitted]")
        self.assertEqual(m.omit_changed_text("-old=value\n+new=value\n" + prose), prose)


class _LoopbackHandler(BaseHTTPRequestHandler):
    requests_seen = []
    score = 0.08

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw)
        type(self).requests_seen.append({"path": self.path, "body": body, "bytes": len(raw.encode("utf-8"))})
        questions = body.get("questions", {})
        answers = {qid: {"type": "noul", "noul": type(self).score} for qid in questions}
        payload = {
            "model": body["model"],
            "answers": answers,
            "usage": {"input_tokens": 64, "output_tokens": 2, "cost": 0.00001},
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))


class PureModelLimitsAndCleanupTests(unittest.TestCase):
    """Pure in-process tests (no I/O) for catalog limits, routing overrides, preflight, and cleanup."""

    def test_every_approved_model_has_catalog_tokens_and_byte_limits(self):
        expected_tokens = {
            "baseten/bison-1-20261120": 135168,
            "baseten/elephant-1-20261021": 16384,
            "cloudflare/clef-2-20261211": 65536,
            "google/gemini-decision-2-20261215": 262144,
            "levanto/sage2-20261209": 32768,
            "liquid/d1.3-20261210": 65536,
            "liquid/d1.3-ultra-20261130": 65536,
            "microsoft/microsoft-decision-1.1-20261117": 32768,
            "nace-ai/drex-max-20261016": 262144,
            "nace-ai/drex-max-v2-20261214": 262144,
            "nvidia/nemotron-3.5-decision-8b-20261208": 131072,
            "openai/gpt-6-luna-decisions-20261006": 1050000,
            "perplexity/guardian-1-decider-20261216": 262144,
            "typesafe/jev-1.14-20261014": 262144,
            "typesafe/jev-1.16-20261216": 262144,
        }
        self.assertEqual(set(m.MODEL_LIMITS.keys()), set(m.APPROVED_MODELS))
        for model_id, exp_tok in expected_tokens.items():
            lim = m.MODEL_LIMITS[model_id]
            self.assertEqual(lim.max_input_tokens, exp_tok, model_id)
            self.assertEqual(lim.max_input_bytes, 250_000, model_id)

    def test_encode_delivered_and_golden_helpers_are_deleted(self):
        for symbol in ("encode_delivered", "GOLDEN_ENCODING", "GOLDEN_MIN_PATCH_BYTES", "_encode_golden"):
            self.assertFalse(hasattr(m, symbol), symbol)
        self.assertFalse(hasattr(eng, "encode_delivered"))

    def test_token_budget_handles_dense_input_across_models(self):
        sample = "a!$;𐀀" * 1000
        q = m.QuestionSpec("q1", "Check?", "yes", "no")
        self.assertGreaterEqual(m.estimate_request_tokens(sample, [q]), len(sample.encode()))

    def test_check_request_limits_enforces_tokens_and_bytes_independently(self):
        q = m.QuestionSpec("q1", "Short question?", "yes", "no")
        # Token-limited only
        with self.assertRaises(m.OverLimitError) as tok_exc:
            m.check_request_limits(
                model=m.DEFAULT_MODEL,
                text="a" * 300,
                questions=[q],
                payload_bytes=500,
                limits=m.ModelLimits(max_input_tokens=50, max_input_bytes=10_000),
            )
        self.assertEqual(tok_exc.exception.limit_kind, "input_tokens")

        # Byte-limited only
        with self.assertRaises(m.OverLimitError) as byte_exc:
            m.check_request_limits(
                model=m.DEFAULT_MODEL,
                text="a" * 100,
                questions=[q],
                payload_bytes=250,
                limits=m.ModelLimits(max_input_tokens=10_000, max_input_bytes=200),
            )
        self.assertEqual(byte_exc.exception.limit_kind, "input_bytes")

    def test_routing_accepts_optional_model_limits_and_rejects_invalid(self):
        base = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        self.assertEqual(parse_routing_config(base), default_routing_config())
        self.assertNotIn("model_limits", routing_config_to_dict(parse_routing_config(base)))

        with_limits = json.loads(json.dumps(base))
        with_limits["model_limits"] = {
            "liquid/d1.3-ultra-20261130": {"max_input_tokens": 1000, "max_input_bytes": 4000}
        }
        cfg = parse_routing_config(with_limits)
        self.assertEqual(cfg.limits_for("liquid/d1.3-ultra-20261130"), m.ModelLimits(1000, 4000))
        self.assertEqual(cfg.limits_for("baseten/elephant-1-20261021"), m.MODEL_LIMITS["baseten/elephant-1-20261021"])
        rolled = with_serial_rollback_limits(cfg)
        self.assertEqual(routing_config_to_dict(rolled)["model_limits"], with_limits["model_limits"])

        def bad(mutator):
            copy = json.loads(json.dumps(with_limits))
            mutator(copy)
            with self.assertRaises(ValueError):
                parse_routing_config(copy)

        bad(lambda d: d.update({"model_limits": []}))
        for field in ("max_input_bytes", "max_input_tokens"):
            bad(lambda d: d["model_limits"][m.DEFAULT_MODEL].update({field: getattr(m.MODEL_LIMITS[m.DEFAULT_MODEL], field) + 1}))
        bad(lambda d: d["model_limits"].update({"liquid/d1.3-ultra": {"max_input_tokens": 10, "max_input_bytes": 10}}))
        bad(lambda d: d["model_limits"]["liquid/d1.3-ultra-20261130"].pop("max_input_bytes"))
        bad(lambda d: d["model_limits"]["liquid/d1.3-ultra-20261130"].update({"extra": 1}))
        bad(lambda d: d["model_limits"]["liquid/d1.3-ultra-20261130"].update({"max_input_tokens": True}))
        bad(lambda d: d["model_limits"]["liquid/d1.3-ultra-20261130"].update({"max_input_bytes": 0}))
        bad(lambda d: d["model_limits"]["liquid/d1.3-ultra-20261130"].update({"max_input_tokens": -5}))
        bad(lambda d: d["model_limits"]["liquid/d1.3-ultra-20261130"].update({"max_input_tokens": 10.5}))


class LoopbackPreflightAndSpotterTests(unittest.TestCase):
    """Exercise cli.py routing overrides through the real command and loopback HTTP."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _LoopbackHandler.requests_seen = []
        _LoopbackHandler.score = 0.08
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
            "OPENROUTER_API_KEY": "sk-or-v1-test-spotter-key-0001",
            "T3CODE_THREAD_ID": "thread-spotter",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _write_model_limits(self, model: str, *, max_input_tokens: int, max_input_bytes: int) -> None:
        cfg = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        cfg["model_limits"] = {
            model: {"max_input_tokens": max_input_tokens, "max_input_bytes": max_input_bytes}
        }
        self.routing_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def _run(self, *args, stdin_text=None):
        return inproc.run(CLI, *args, env=self.env, input=stdin_text, timeout=15, isolated=False)

    def _logs(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()] if p.exists() else []

    def _write_intent_files(self, *, owner: str = "Keep auth checks strict.", asks: str = "Verify auth.", diff: str = "+check_auth()"):
        p_owner = self.root / "owner.txt"
        p_asks = self.root / "asks.txt"
        p_diff = self.root / "diff.txt"
        p_owner.write_text(owner, encoding="utf-8")
        p_asks.write_text(asks, encoding="utf-8")
        p_diff.write_text(diff, encoding="utf-8")
        return p_owner, p_asks, p_diff

    def test_two_configured_limits_trigger_over_limit_with_zero_http(self):
        p_owner, p_asks, p_diff = self._write_intent_files(owner="x" * 600)

        # 1) Token limit breached, byte limit generous -> exact stdout, exit 0, zero HTTP
        self._write_model_limits(m.DEFAULT_MODEL, max_input_tokens=150, max_input_bytes=100_000)
        for kind in ("delivered", "spotter"):
            _LoopbackHandler.requests_seen = []
            res = self._run(
                "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", kind, "--turn-key", f"tok-{kind}"
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout, "intent-preservation: over-limit\n")
            self.assertEqual(_LoopbackHandler.requests_seen, [])

        # 2) Byte limit breached, token limit generous -> exact stdout, exit 0, zero HTTP
        self._write_model_limits(m.DEFAULT_MODEL, max_input_tokens=50_000, max_input_bytes=800)
        _LoopbackHandler.requests_seen = []
        res_b = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", "spotter", "--turn-key", "byte-spot"
        )
        self.assertEqual(res_b.returncode, 0, res_b.stderr)
        self.assertEqual(res_b.stdout, "intent-preservation: over-limit\n")
        self.assertEqual(_LoopbackHandler.requests_seen, [])

        rows = [r for r in self._logs() if r["action"] == "intent"]
        self.assertEqual([r["outcome"] for r in rows], ["over-limit", "over-limit", "over-limit"])
        self.assertTrue(all(r.get("attempts") == 0 and r.get("retries") == 0 for r in rows))
        self.assertEqual(rows[1].get("kind"), "spotter")
        self.assertEqual(rows[2].get("kind"), "spotter")

    def test_preflight_counts_questions_and_criteria_across_single_and_batch_dispatch(self):
        # Single request fits state text alone, but adding question + criteria pushes over byte limit -> no HTTP
        adapter = OpenRouterDecisionAdapter(
            api_key="sk-or-v1-test-spotter-key-0001",
            api_base=f"http://127.0.0.1:{self.port}/api/v1/systemone",
            allow_loopback=True,
            model_limits={m.DEFAULT_MODEL: m.ModelLimits(max_input_tokens=50_000, max_input_bytes=220)},
        )
        retrying = RetryingClassifier(adapter, timeout_s=5.0, deadline_s=10.0)
        small_q = m.QuestionSpec("q1", "Short?", "yes " + ("t" * 120), "no " + ("f" * 120))
        with self.assertRaises(m.OverLimitError):
            retrying.classify(m.DEFAULT_MODEL, small_q, "tiny state")
        self.assertEqual(retrying.last_attempts, 0)
        self.assertEqual(retrying.last_retries, 0)
        self.assertEqual(_LoopbackHandler.requests_seen, [])

        # Batch request (classify_many) with 3 questions pushes over limit -> no HTTP, no retries
        batch_qs = [
            m.QuestionSpec("q1", "First?" + ("a" * 50), "yes", "no"),
            m.QuestionSpec("q2", "Second?" + ("b" * 50), "yes", "no"),
            m.QuestionSpec("q3", "Third?" + ("c" * 50), "yes", "no"),
        ]
        with self.assertRaises(m.OverLimitError):
            retrying.classify_many(m.DEFAULT_MODEL, batch_qs, "tiny state")
        self.assertEqual(retrying.last_attempts, 0)
        self.assertEqual(retrying.last_retries, 0)
        self.assertEqual(_LoopbackHandler.requests_seen, [])

        # Stop batch CLI also refuses to dispatch and logs over-limit with 0 retries when stop model limit is exceeded
        self._write_model_limits(m.DEFAULT_MODEL, max_input_tokens=50_000, max_input_bytes=500)
        msg = self.root / "stop.txt"
        msg.write_text("Clean verified reply.")
        r_stop = self._run("stop", "--message-file", str(msg), "--turn-key", "stop-over")
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertEqual(_LoopbackHandler.requests_seen, [])
        stop_rows = [r for r in self._logs() if r["action"] == "stop"]
        self.assertEqual(len(stop_rows), 1)
        self.assertEqual(stop_rows[0]["outcome"], "over-limit")
        self.assertEqual(stop_rows[0]["attempts"], 0)
        self.assertEqual(stop_rows[0]["retries"], 0)

    def test_spotter_kind_loopback_pass_refuse_and_preserved_delivered_and_plan(self):
        p_owner, p_asks, p_diff = self._write_intent_files(
            owner="Require token auth on every route.",
            asks="Auth middleware required.",
            diff="@@ -10,2 +10,2 @@\n-require_auth()\n+pass\n",
        )
        # Spotter pass
        _LoopbackHandler.score = 0.12
        r_pass = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", "spotter", "--turn-key", "sp-pass"
        )
        self.assertEqual(r_pass.returncode, 0, r_pass.stderr)
        self.assertEqual(r_pass.stdout, "intent-preservation: pass\n")
        req = _LoopbackHandler.requests_seen[-1]["body"]
        self.assertIn("CHANGED HUNK (partial view of the diff):\n", req["state"]["text"])
        self.assertNotIn("require_auth()", req["state"]["text"])
        self.assertEqual(
            req["questions"]["q1"]["instructions"],
            "Does this changed hunk give concrete evidence of violating or dropping an owner requirement? "
            "Do not treat absence from this partial view as a violation.",
        )

        # Spotter refuse in once mode, then let-through on repeat
        _LoopbackHandler.score = 0.91
        r_ref = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", "spotter", "--turn-key", "sp-ref"
        )
        self.assertEqual(r_ref.returncode, 2)
        self.assertIn("intent-preservation / playbook:cd5df9fd", r_ref.stderr)

        r_rep = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", "spotter", "--turn-key", "sp-ref"
        )
        self.assertEqual(r_rep.returncode, 0)
        self.assertEqual(r_rep.stdout, "intent-preservation: let-through\n")

        # Delivered and plan semantics remain intact (and unclipped)
        _LoopbackHandler.score = 0.50
        r_deliv = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--turn-key", "deliv-50"
        )
        self.assertEqual(r_deliv.returncode, 2)  # delivered uses >= 0.5
        r_plan = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", "plan", "--turn-key", "plan-50"
        )
        self.assertEqual(r_plan.returncode, 0)  # plan uses strict > 0.5
        self.assertEqual(r_plan.stdout, "intent-preservation: pass\n")

        spot_rows = [r for r in self._logs() if r.get("kind") == "spotter"]
        self.assertEqual([r["outcome"] for r in spot_rows], ["pass", "refused", "let-through"])

    def test_invalid_model_limits_in_routing_exits_2_without_http(self):
        cfg = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        cfg["model_limits"] = {"liquid/d1.3-ultra-20261130": {"max_input_tokens": 0, "max_input_bytes": 1000}}
        self.routing_file.write_text(json.dumps(cfg), encoding="utf-8")
        p_owner, p_asks, p_diff = self._write_intent_files()
        res = self._run(
            "intent", "--messages", str(p_owner), "--asks", str(p_asks), "--diff-stat", str(p_diff), "--kind", "spotter", "--turn-key", "bad-lim"
        )
        self.assertEqual(res.returncode, 2)
        self.assertEqual(_LoopbackHandler.requests_seen, [])


if __name__ == "__main__":
    unittest.main()
