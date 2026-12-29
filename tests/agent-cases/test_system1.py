#!/usr/bin/env python3
"""Tests for agent-cases's internal System One grader (`grade`) and benchmark runner (`bench`)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

from agent_cases.system1 import (  # noqa: E402
    DEFAULT_MODEL,
    evaluate_bench,
    main as system1_main,
    run_bench,
)

AGENT_CASES_CLI = REPO / "dot_local/bin/executable_agent-cases"
SYSTEM1_SCRIPT = REPO / "dot_local/share/agent-harness/agent_cases/system1.py"
GOLD_ASSERTION = REPO / "dot_local/share/agent-harness/agent_check/gold/unverified-assertion.jsonl"


class _StubHandler(BaseHTTPRequestHandler):
    behavior = "ok"
    requests_seen = []

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).requests_seen.append(body)
        if type(self).behavior == "http500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"server error")
            return
        text = body["state"]["text"]
        noul = 0.95 if "UNSUPPORTED" in text or "POSITIVE" in text else 0.05
        if "BOUNDARY" in text:
            noul = 0.5
        if type(self).behavior == "timeout" and len(type(self).requests_seen) == 1:
            self.rfile.read(1)  # Withhold the response until the client times out and closes the connection.
            return
        resp = {
            "model": body["model"],
            "answers": {k: {"type": "noul", "noul": noul} for k in body["questions"]},
            "usage": {"input_tokens": 50, "output_tokens": 0},
        }
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(resp).encode("utf-8"))


class System1UnitTests(unittest.TestCase):
    def test_evaluate_bench_recall_and_precision_boundaries(self):
        p_small = [(True, True)] * 39 + [(False, False)] * 40
        r_small = evaluate_bench("unverified-assertion", DEFAULT_MODEL, p_small)
        self.assertFalse(r_small.eligible)
        self.assertIn("need >= 40 positives", r_small.reason)

        p_low_recall = [(True, True)] * 35 + [(True, False)] * 5 + [(False, False)] * 40
        r_low = evaluate_bench("unverified-assertion", DEFAULT_MODEL, p_low_recall)
        self.assertFalse(r_low.eligible)
        self.assertIn("recall", r_low.reason)

        p_ok = [(True, True)] * 36 + [(True, False)] * 4 + [(False, False)] * 40
        r_ok = evaluate_bench("unverified-assertion", DEFAULT_MODEL, p_ok)
        self.assertTrue(r_ok.eligible)
        self.assertAlmostEqual(r_ok.recall, 0.90)

    def test_run_bench_rejects_unknown_kind_and_plan_on_non_intent(self):
        common = dict(model=DEFAULT_MODEL, classifier=None, state=None, log=None, now_utc=lambda: "", now_ms=lambda: 0, new_id=lambda: "x")
        with self.assertRaises(ValueError):
            run_bench(rule="intent-preservation", samples=[], promote=False, session=None, kind="draft", **common)
        with self.assertRaises(ValueError):
            run_bench(rule="unverified-assertion", samples=[], promote=False, session=None, kind="plan", **common)


class System1CLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _StubHandler.behavior = "ok"
        _StubHandler.requests_seen = []
        self.env = {
            "HOME": str(self.root),
            "PATH": os.environ["PATH"],
            "XDG_STATE_HOME": str(self.root / "state"),
            "AGENT_OPS_STATE_DIR": str(self.root / "state/agent-ops"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-ops/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "guard.jsonl"),
            "OPENROUTER_API_KEY": "sk-or-v1-test-local",
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.server.server_port}/api/v1/systemone",
        }

    def test_grade_pass_refuse_and_fail_open(self):
        claim = self.root / "claim.txt"
        ev = self.root / "evidence.txt"
        claim.write_text("The answer says two parts are missing.", encoding="utf-8")
        ev.write_text("Two parts are missing from the design.", encoding="utf-8")
        r_pass = subprocess.run([sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r_pass.returncode, 0, r_pass.stderr)
        self.assertIn("claim-check: pass", r_pass.stdout)

        ev.write_text("UNSUPPORTED claim.", encoding="utf-8")
        r_ref = subprocess.run([sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
                               env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r_ref.returncode, 2)
        self.assertIn("agent-check [claim-check / playbook:5e3b1a97]", r_ref.stderr)

        _StubHandler.behavior = "http500"
        r_err = subprocess.run([sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
                               env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r_err.returncode, 0)
        self.assertIn("claim-check: error-let-through", r_err.stdout)

    def test_grade_respects_disabled_claim_check_route_and_custom_criteria(self):
        seed = json.loads((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"))
        claim = self.root / "claim.txt"
        ev = self.root / "evidence.txt"
        claim.write_text("The answer says two parts are missing.", encoding="utf-8")
        ev.write_text("Two parts are missing from the design.", encoding="utf-8")

        for disable_patch in ({"status": "disabled"}, {"enabled": False}):
            with self.subTest(disable_patch=disable_patch):
                _StubHandler.requests_seen = []
                cfg = json.loads(json.dumps(seed))
                cfg["roles"]["claim-check"] = {
                    "model": DEFAULT_MODEL,
                    "status": "active",
                    "batch_limit": 1,
                    "max_latency_ms": 5000,
                    "calibrator": {"type": "identity"},
                    "t_low": 0.5,
                    "t_high": 0.5,
                    "questions": {
                        "claim-check": {
                            "instructions": "Custom disabled question?",
                            "criteria": {"true": "yes custom", "false": "no custom"},
                        }
                    },
                    **disable_patch,
                }
                routing_file = self.root / "routing-disabled.json"
                routing_file.write_text(json.dumps(cfg), encoding="utf-8")
                env = {**self.env, "AGENT_CHECK_ROUTING_FILE": str(routing_file)}
                r = subprocess.run(
                    [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
                    env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("claim-check: skipped-off", r.stdout)
                self.assertEqual(_StubHandler.requests_seen, [])

        cfg_custom = json.loads(json.dumps(seed))
        cfg_custom["roles"]["claim-check"] = {
            "model": DEFAULT_MODEL,
            "status": "active",
            "batch_limit": 1,
            "max_latency_ms": 5000,
            "calibrator": {"type": "identity"},
            "t_low": 0.5,
            "t_high": 0.5,
            "questions": {
                "claim-check": {
                    "instructions": "Custom claim-check prompt?",
                    "criteria": {"true": "custom unsupported criterion", "false": "custom supported criterion"},
                }
            },
        }
        routing_custom = self.root / "routing-custom.json"
        routing_custom.write_text(json.dumps(cfg_custom), encoding="utf-8")
        env_custom = {**self.env, "AGENT_CHECK_ROUTING_FILE": str(routing_custom)}
        r_custom = subprocess.run(
            [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
            env=env_custom, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r_custom.returncode, 0, r_custom.stderr)
        self.assertIn("claim-check: pass", r_custom.stdout)
        self.assertEqual(len(_StubHandler.requests_seen), 1)
        q1 = _StubHandler.requests_seen[0]["questions"]["q1"]
        self.assertEqual(q1["instructions"], "Custom claim-check prompt?")
        self.assertEqual(q1["criteria"]["true"], "custom unsupported criterion")
        self.assertEqual(q1["criteria"]["false"], "custom supported criterion")

    def test_plan_question_and_score_boundary(self):
        gold = self.root / "boundary.jsonl"
        gold.write_text(json.dumps({"text": "BOUNDARY", "expected": False}) + "\n")
        for kind, fp in (("plan", 0), ("delivered", 1)):
            result = subprocess.run([str(AGENT_CASES_CLI), "bench", "--rule", "intent-preservation",
                                     "--kind", kind, "--gold", str(gold)], env=self.env, capture_output=True, text=True)
            self.assertIn(f"fp={fp}", result.stdout, result.stderr)
            prompt = _StubHandler.requests_seen[-1]["questions"]["q1"]["instructions"]
            self.assertEqual("Does the plan leave out" in prompt, kind == "plan")
            row = json.loads(Path(self.env["AGENT_OPS_LOG"]).read_text().splitlines()[-1])
            self.assertEqual(row.get("kind", "delivered"), kind)

    def test_bench_recovers_from_one_timeout(self):
        _StubHandler.behavior = "timeout"
        gold = self.root / "timeout.jsonl"
        gold.write_text(json.dumps({"text": "POSITIVE", "expected": True}) + "\n")
        result = subprocess.run([str(AGENT_CASES_CLI), "bench", "--rule", "intent-preservation", "--gold", str(gold),
                                 "--timeout", "0.3", "--deadline", "3", "--promote"], env=self.env, capture_output=True, text=True)
        self.assertIn("tp=1", result.stdout, result.stderr)
        self.assertIn("promoted=unavailable", result.stdout)
        self.assertEqual(len(_StubHandler.requests_seen), 2)

    def test_agent_cases_bench_cli_evaluates_gold_set_and_promotes(self):
        gold = self.root / "gold.jsonl"
        rows = [json.dumps({"text": f"POSITIVE claim {i}", "expected": True}) for i in range(40)] + [
            json.dumps({"text": f"clean claim {i}", "expected": False}) for i in range(40)
        ]
        gold.write_text("\n".join(rows) + "\n", encoding="utf-8")
        res = subprocess.run(
            [str(AGENT_CASES_CLI), "bench", "--rule", "unverified-assertion", "--gold", str(gold), "--promote"],
            env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("ELIGIBLE rule=unverified-assertion", res.stdout)
        modes = json.loads((self.root / "state/agent-ops/modes.json").read_text(encoding="utf-8"))
        self.assertEqual(modes["unverified-assertion"], "once")

    def test_passing_without_promotion_preserves_mode(self):
        gold = self.root / "gold.jsonl"
        gold.write_text("".join(json.dumps({"text": word, "expected": positive}) + "\n"
                                for word, positive in (("POSITIVE", True), ("clean", False)) for _ in range(40)))
        modes = Path(self.env["AGENT_OPS_STATE_DIR"]) / "modes.json"
        modes.parent.mkdir(parents=True)
        modes.write_text('{"unverified-assertion":"off"}')
        result = subprocess.run([str(AGENT_CASES_CLI), "bench", "--rule", "unverified-assertion", "--gold", str(gold)],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ELIGIBLE rule=", result.stdout)
        self.assertIn("promoted=not-requested", result.stdout)
        self.assertEqual(json.loads(modes.read_text()), {"unverified-assertion": "off"})

    def test_eligible_score_cannot_claim_a_failed_mode_write(self):
        gold = self.root / "gold.jsonl"
        gold.write_text("".join(json.dumps({"text": word, "expected": positive}) + "\n"
                                for word, positive in (("POSITIVE", True), ("clean", False)) for _ in range(40)))
        (Path(self.env["AGENT_OPS_STATE_DIR"]) / "modes.json").mkdir(parents=True)
        result = subprocess.run([str(AGENT_CASES_CLI), "bench", "--rule", "claim-check", "--gold", str(gold), "--promote"],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("promotion unavailable", result.stderr)
        self.assertNotIn("promoted=once", result.stdout)
        self.assertEqual(json.loads(Path(self.env["AGENT_OPS_LOG"]).read_text().splitlines()[-1])["outcome"], "error")

    def test_claim_check_saved_off_mode_and_legacy_vouch_off_skip_model_and_bench_promotes(self):
        claim = self.root / "claim-mode.txt"
        ev = self.root / "ev-mode.txt"
        claim.write_text("POSITIVE unsupported claim", encoding="utf-8")
        ev.write_text("no evidence", encoding="utf-8")
        modes_path = self.root / "state/agent-ops/modes.json"
        modes_path.parent.mkdir(parents=True, exist_ok=True)
        for key in ("claim-check", "vouch"):
            with self.subTest(mode_key=key):
                _StubHandler.requests_seen.clear()
                modes_path.write_text(json.dumps({key: "off"}), encoding="utf-8")
                r = subprocess.run(
                    [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
                    env=self.env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("claim-check: skipped-off", r.stdout)
                self.assertEqual(_StubHandler.requests_seen, [])

        gold = self.root / "gold-claim.jsonl"
        rows = [json.dumps({"text": f"POSITIVE claim {i}", "expected": True}) for i in range(40)] + [
            json.dumps({"text": f"clean claim {i}", "expected": False}) for i in range(40)
        ]
        gold.write_text("\n".join(rows) + "\n", encoding="utf-8")
        res = subprocess.run(
            [str(AGENT_CASES_CLI), "bench", "--rule", "claim-check", "--gold", str(gold), "--promote"],
            env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("ELIGIBLE rule=claim-check", res.stdout)
        modes = json.loads(modes_path.read_text(encoding="utf-8"))
        self.assertEqual(modes["claim-check"], "once")
        self.assertIn("promoted=once", res.stdout)

        # Once mode: recognizes pre-update 12-hex seen-refusals.json key and lets identical repeat through
        import hashlib
        seen_path = self.root / "state/agent-ops/seen-refusals.json"
        legacy_key = f"sess-legacy:claim-check:{hashlib.sha256((claim.read_text(encoding='utf-8') + chr(0) + ev.read_text(encoding='utf-8')).encode('utf-8')).hexdigest()[:12]}"
        seen_path.write_text(json.dumps({legacy_key: True}), encoding="utf-8")
        r_legacy = subprocess.run(
            [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
            env={**self.env, "T3CODE_THREAD_ID": "sess-legacy"}, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r_legacy.returncode, 0, r_legacy.stdout + r_legacy.stderr)
        self.assertIn("claim-check: let-through", r_legacy.stdout)

        sess_env = {**self.env, "T3CODE_THREAD_ID": "sess-once-1"}
        r1 = subprocess.run(
            [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
            env=sess_env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r1.returncode, 2, r1.stdout + r1.stderr)
        r2 = subprocess.run(
            [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
            env=sess_env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("claim-check: let-through", r2.stdout)

        # Count mode: logs counted with mode=count and does not refuse
        modes_path.write_text(json.dumps({"claim-check": "count"}), encoding="utf-8")
        rc = subprocess.run(
            [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
            env=sess_env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(rc.returncode, 0, rc.stdout + rc.stderr)
        self.assertIn("claim-check: counted", rc.stdout)
        log_rows = [json.loads(l) for l in (self.root / "state/agent-ops/agent-check.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        grade_rows = [r for r in log_rows if r.get("action") == "claim-check"]
        self.assertEqual([r["mode"] for r in grade_rows[-3:]], ["once", "once", "count"])
        self.assertEqual([r["outcome"] for r in grade_rows[-3:]], ["refused", "let-through", "counted"])

        # `agent-check mode all default` clears saved claim-check and legacy vouch off switches so grading resumes
        agent_check_cli = REPO / "dot_local/bin/executable_agent-check"
        for key in ("claim-check", "vouch"):
            with self.subTest(reset_key=key):
                modes_path.write_text(json.dumps({key: "off"}), encoding="utf-8")
                reset = subprocess.run(
                    [str(agent_check_cli), "mode", "all", "default"],
                    env=self.env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(reset.returncode, 0, reset.stdout + reset.stderr)
                after = json.loads(modes_path.read_text(encoding="utf-8"))
                self.assertNotIn("claim-check", after)
                self.assertNotIn("vouch", after)
                resumed = subprocess.run(
                    [sys.executable, "-I", str(SYSTEM1_SCRIPT), "grade", "--claim-file", str(claim), "--evidence-file", str(ev)],
                    env=sess_env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(resumed.returncode, 2, resumed.stdout + resumed.stderr)

    def test_shipped_unverified_assertion_gold_set_is_valid_40y_40n(self):
        lines = [json.loads(l) for l in GOLD_ASSERTION.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertGreaterEqual(sum(1 for r in lines if r["expected"]), 40)
        self.assertGreaterEqual(sum(1 for r in lines if not r["expected"]), 40)


if __name__ == "__main__":
    unittest.main()
