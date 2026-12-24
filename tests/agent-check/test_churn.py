#!/usr/bin/env python3
"""`agent-check churn`: what code decides alone, the two questions, and what a failure prints. The real command runs, and its model calls go to a small server on this machine."""
from __future__ import annotations

import itertools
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


def rnd(findings, diff="d", stat="1 file changed"):
    return {"findings": findings, "diff": diff, "diffStat": stat}


class ModelServer(BaseHTTPRequestHandler):
    """Answers yes to the questions in `yes`, or fails every call with `status`."""
    yes, status, texts = (), 200, []

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).texts.append(body["state"]["text"])
        answers = {q: {"type": "noul", "noul": 0.9 if q in self.yes else 0.1} for q in body["questions"]}
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"model": body["model"], "answers": answers, "usage": {"input_tokens": 100, "output_tokens": 0, "cost": 0.001}}).encode())


class ByCode(unittest.TestCase):
    def test_code_decides_alone_when_it_can(self):
        for rounds, verdict in [
            ([rnd(["a"]), rnd([])], "progress"),
            ([rnd(["a", "b"]), rnd(["c"]), rnd(["b ", "a"])], "churn"),  # the same findings as round 1, in another order
            ([rnd(["a", "b"]), rnd(["c"])], "progress"),
            ([rnd(["a", "b"]), rnd(["c"]), rnd(["d"]), rnd(["e", "f"])], "churn"),  # two rounds without a new low
            ([rnd(["a", "b", "c"]), rnd(["d", "e"]), rnd(["f", "g"]), rnd(["h"])], "progress"),  # a new low after a stall
            ([rnd(["a"]), rnd(["b"])], None),  # one round without a new low: the model is asked
        ]:
            result = churn.by_code(churn.parse_churn_input({"rounds": rounds}))
            self.assertEqual(result and result.verdict, verdict, rounds)


class Churn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ModelServer.yes, ModelServer.status, ModelServer.texts = (), 200, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelServer)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.log = Path(tmp.name) / "agent-check.jsonl"
        self.routing = Path(tmp.name) / "routing.json"
        self.routing.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
        self.env = {
            **os.environ, "AGENT_OPS_STATE_DIR": tmp.name, "AGENT_OPS_LOG": str(self.log), "AGENT_CHECK_ROUTING_FILE": str(self.routing),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1", "OPENROUTER_API_BASE": f"http://127.0.0.1:{server.server_address[1]}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-churn-key-0001",
        }

    def run_cli(self, stdin):
        done = inproc.run(CLI, "churn", env=self.env, input=stdin, timeout=30, isolated=False)
        return done.returncode, done.stdout, done.stderr

    def judge(self, *rounds):
        code, out, err = self.run_cli(json.dumps({"rounds": rounds}))
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_the_command_asks_no_model_when_code_decides(self):
        self.assertEqual(self.judge(rnd(["a"]), rnd(["a"]))["verdict"], "churn")
        self.assertEqual(ModelServer.texts, [])

    def test_the_two_questions(self):
        for repeat, oscillate in itertools.product([False, True], repeat=2):
            want = "churn" if oscillate or repeat else "uncertain"
            ModelServer.yes = [q for q, on in (("repeat", repeat), ("oscillate", oscillate)) if on]
            got = self.judge(rnd(["a"]), rnd(["b"]))
            self.assertEqual(got["verdict"], want, (repeat, oscillate))
        row = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((row["action"], row["outcome"], row["cost_usd"]), ("churn", "churn", 0.001))

    def test_the_model_reads_the_last_rounds_cut_to_size(self):
        self.judge(*[rnd([f"finding {i}"] * (3 if i < 7 else i - 6), diff=f"diff {i} " + "x" * 9000) for i in range(1, 9)])
        [text] = ModelServer.texts
        self.assertNotIn("ROUND 2\n", text)
        self.assertIn("EARLIER ROUND 3\nFINDINGS:\n- finding 3", text)
        self.assertIn("CURRENT ROUND 8\nFINDINGS:\n- finding 8", text)
        self.assertLess(len(text), churn.MAX_ROUNDS * (churn.MAX_DIFF_CHARS + 200))

    def test_a_model_failure_is_uncertain_and_logged(self):
        ModelServer.status = 400
        got = self.judge(rnd(["a"]), rnd(["b"]))
        self.assertEqual(got, {"verdict": "uncertain", "summary": "the check could not run: openrouter HTTP 400"})
        self.assertEqual(json.loads(self.log.read_text())["outcome"], "error")

    def test_bad_input_and_a_disabled_role_exit_2(self):
        for stdin in ["private text", "[]", json.dumps({"rounds": [rnd(["a"])]}), json.dumps({"rounds": [rnd(["a"]), rnd("b")]}), json.dumps({"rounds": [rnd(["a"]), {"findings": []}]})]:
            code, out, err = self.run_cli(stdin)
            self.assertEqual((code, out), (2, ""), stdin)
            self.assertNotIn("private text", err)
        raw = json.loads(self.routing.read_text())
        raw["roles"]["churn"] = {**raw["roles"]["intent"], "status": "disabled", "questions": {
            q: {"instructions": q, "criteria": {"true": "yes", "false": "no"}} for q in churn.QUESTIONS}}
        self.routing.write_text(json.dumps(raw))
        code, _, err = self.run_cli(json.dumps({"rounds": [rnd(["a"]), rnd([])]}))
        self.assertEqual(code, 2)
        self.assertIn("disabled", err)


if __name__ == "__main__":
    unittest.main()
