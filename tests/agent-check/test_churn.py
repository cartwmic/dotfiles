#!/usr/bin/env python3
"""`agent-check churn`: full-text findings with worked examples, sharper repeat question, and fail-open behavior on empty credit or errors."""
from __future__ import annotations

import json
import os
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
from agent_check.usecases import churn  # noqa: E402

CLI = REPO / "dot_local/bin/executable_agent-check"


def finding(breaks: str, where: str = "app.py:10"):
    return {"where": where, "breaks": breaks}


class ModelServer(BaseHTTPRequestHandler):
    score, status, bodies = 0.1, 200, []

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).bodies.append(body)
        answers = {q: {"type": "noul", "noul": self.score} for q in body["questions"]}
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(
            json.dumps(
                {
                    "model": body["model"],
                    "answers": answers,
                    "usage": {"input_tokens": 250, "output_tokens": 0, "cost": 0.0001},
                }
            ).encode()
        )


class PureFormatting(unittest.TestCase):
    def test_format_keeps_full_text_prepends_six_examples_and_scrubs_secrets(self):
        long_finding = "The retry loop drops state " + ("detail " * 120) + "sk-or-v1-secret1234567890"
        rounds = churn.parse_churn_input(
            {"rounds": [[finding(long_finding, "src/a.ts:1")], [finding("Still drops state", "")]]}
        )
        text = churn.format_churn_text(rounds)
        for idx in range(1, 7):
            self.assertIn(f"Example {idx} ", text)
        self.assertIn("NOW JUDGE THIS REVIEW:", text)
        self.assertIn("Round 1\n- [src/a.ts:1] The retry loop drops state", text)
        self.assertIn("detail " * 120, text)
        self.assertNotIn("sk-or-v1-secret1234567890", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("Round 2\n- Still drops state", text)

    def test_parse_rejects_bad_shapes(self):
        for bad in [
            None,
            [],
            {},
            {"rounds": [[finding("only one round")]]},
            {"rounds": [[finding("ok")], []]},
            {"rounds": [[finding("ok")], ["plain string"]]},
            {"rounds": [[finding("ok")], [{"where": "a.py", "breaks": "   "}]]},
            {"rounds": [[finding("ok")], [{"where": 123, "breaks": "x"}]]},
        ]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                churn.parse_churn_input(bad)


class ChurnCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ModelServer.score, ModelServer.status, ModelServer.bodies = 0.1, 200, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelServer)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.log = Path(tmp.name) / "agent-check.jsonl"
        self.routing = Path(tmp.name) / "routing.json"
        self.routing.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": tmp.name,
            "AGENT_OPS_LOG": str(self.log),
            "AGENT_CHECK_ROUTING_FILE": str(self.routing),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{server.server_address[1]}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-churn-key-0001",
        }

    def run_cli(self, stdin):
        done = inproc.run(CLI, "churn", env=self.env, input=stdin, timeout=30, isolated=False)
        return done.returncode, done.stdout, done.stderr

    def judge(self, *rounds):
        code, out, err = self.run_cli(json.dumps({"rounds": list(rounds)}))
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_repeat_question_and_examples_drive_churn_and_progress(self):
        ModelServer.score = 0.92
        hit = self.judge([finding("Bug A", "x.ts:1")], [finding("Bug A still broken", "x.ts:2")])
        self.assertEqual(hit["verdict"], "churn")
        self.assertAlmostEqual(hit["score"], 0.92)
        self.assertAlmostEqual(hit["cost_usd"], 0.0001)
        req = ModelServer.bodies[-1]
        self.assertEqual(list(req["questions"].keys()), ["repeat"])
        self.assertEqual(req["questions"]["repeat"]["instructions"], churn.REPEAT_QUESTION.instructions)
        self.assertIn("WORKED EXAMPLES FROM REAL REVIEWS:", req["state"]["text"])
        self.assertIn("Bug A still broken", req["state"]["text"])

        ModelServer.score = 0.12
        ok = self.judge([finding("Bug A", "x.ts:1")], [finding("Distinct bug B", "y.ts:9")])
        self.assertEqual(ok["verdict"], "progress")
        self.assertAlmostEqual(ok["score"], 0.12)
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(r["action"], r["outcome"], r["confidence"]) for r in rows], [
            ("churn", "churn", 0.92),
            ("churn", "progress", 0.12),
        ])

    def test_empty_credit_402_and_http_errors_fail_open_as_uncertain(self):
        for status in (402, 429, 500):
            ModelServer.status = status
            got = self.judge([finding("Bug A")], [finding("Bug B")])
            self.assertEqual(got["verdict"], "uncertain")
            self.assertIn(f"HTTP {status}", got["summary"])
            self.assertIn(f"HTTP {status}", got["error"])
        outcomes = [json.loads(line)["outcome"] for line in self.log.read_text().splitlines()]
        self.assertEqual(outcomes, ["error", "error", "error"])

    def test_old_create_only_routing_with_oscillate_and_fewer_stays_readable_and_uses_new_question(self):
        raw = json.loads(self.routing.read_text())
        raw["roles"]["churn"] = {
            "model": "liquid/d1.3-ultra-20261130",
            "status": "active",
            "batch_limit": 3,
            "max_latency_ms": 5000,
            "calibrator": {"type": "identity"},
            "t_low": 0.5,
            "t_high": 0.5,
            "questions": {
                "repeat": {"instructions": "Do the findings of the CURRENT round substantially repeat the findings of an earlier round?", "criteria": {"true": "yes", "false": "no"}},
                "oscillate": {"instructions": "Old diff prompt?", "criteria": {"true": "yes", "false": "no"}},
                "fewer": {"instructions": "Old fewer prompt?", "criteria": {"true": "yes", "false": "no"}},
            },
        }
        self.routing.write_text(json.dumps(raw))
        ModelServer.score = 0.88
        got = self.judge([finding("Bug A")], [finding("Bug A again")])
        self.assertEqual(got["verdict"], "churn")
        req = ModelServer.bodies[-1]
        self.assertEqual(list(req["questions"].keys()), ["repeat"])
        self.assertEqual(req["questions"]["repeat"]["instructions"], churn.REPEAT_QUESTION.instructions)

        raw["roles"]["churn"]["questions"]["repeat"]["instructions"] = "Custom tuned repeat question?"
        self.routing.write_text(json.dumps(raw))
        self.judge([finding("Bug A")], [finding("Bug A again")])
        self.assertEqual(ModelServer.bodies[-1]["questions"]["repeat"]["instructions"], "Custom tuned repeat question?")

    def test_prepare_rollback_writes_oscillate_for_previous_version_compatibility(self):
        done = inproc.run(CLI, "prepare-rollback", "--routing-file", str(self.routing), env=self.env, timeout=30, isolated=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        rolled = json.loads(Path(done.stdout.strip()).read_text())
        self.assertEqual(rolled["roles"]["churn"]["batch_limit"], 1)
        self.assertEqual(set(rolled["roles"]["churn"]["questions"]), {"repeat", "oscillate"})
        self.assertTrue(rolled["roles"]["churn"]["questions"]["oscillate"]["instructions"].strip())

    def test_bad_input_and_disabled_role_exit_2_without_echoing_stdin(self):
        for stdin in ["private text", "[]", json.dumps({"rounds": [[finding("only one")]]})]:
            code, out, err = self.run_cli(stdin)
            self.assertEqual((code, out), (2, ""), stdin)
            self.assertNotIn("private text", err)
        raw = json.loads(self.routing.read_text())
        raw["roles"]["churn"] = {
            "model": "liquid/d1.3-ultra-20261130",
            "status": "disabled",
            "batch_limit": 1,
            "max_latency_ms": 5000,
            "calibrator": {"type": "identity"},
            "t_low": 0.5,
            "t_high": 0.5,
            "questions": {"repeat": {"instructions": "q", "criteria": {"true": "yes", "false": "no"}}},
        }
        self.routing.write_text(json.dumps(raw))
        code, _, err = self.run_cli(json.dumps({"rounds": [[finding("a")], [finding("b")]]}))
        self.assertEqual(code, 2)
        self.assertIn("disabled", err)


if __name__ == "__main__":
    unittest.main()
