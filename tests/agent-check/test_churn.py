#!/usr/bin/env python3
"""`agent-check churn`: what code decides alone, the two questions, and what a failure prints. The CLI runs through main() with a fake model."""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

from agent_check.adapters import cli  # noqa: E402
from agent_check.domain.models import ManyVerdict  # noqa: E402
from agent_check.usecases import churn  # noqa: E402


def rnd(findings, diff="d", stat="1 file changed"):
    return {"findings": findings, "diff": diff, "diffStat": stat}


class FakeModel:
    def __init__(self, **answers):
        self.answers, self.texts = answers, []

    def classify_many(self, model, questions, text):
        self.texts.append(text)
        if "error" in self.answers:
            raise self.answers["error"]
        scored = tuple((q.id, 0.9 if self.answers.get(q.id) else 0.1) for q in questions)
        return ManyVerdict(scores=tuple(s for _, s in scored), model=model, input_tokens=100, output_tokens=0, cost_usd=0.001, answers=scored, returned_model=model)


class Churn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "agent-check.jsonl"
        self.routing = Path(tmp.name) / "routing.json"
        self.routing.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
        env = mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp.name, "AGENT_OPS_LOG": str(self.log), "AGENT_CHECK_ROUTING_FILE": str(self.routing)})
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, stdin, model=None):
        out, err = io.StringIO(), io.StringIO()
        adapter = mock.Mock(return_value=model, side_effect=None if model else AssertionError("no model call is needed"))
        with mock.patch.object(cli, "OpenRouterDecisionAdapter", adapter), mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["churn"])
        return code, out.getvalue(), err.getvalue()

    def judge(self, *rounds, model=None):
        code, out, err = self.run_cli(json.dumps({"rounds": rounds}), model)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_code_decides_alone_when_it_can(self):
        for rounds, verdict in [
            ([rnd(["a"]), rnd([])], "progress"),
            ([rnd(["a", "b"]), rnd(["c"]), rnd(["b ", "a"])], "churn"),  # the same findings as round 1, in another order
            ([rnd(["a", "b"]), rnd(["c"])], "progress"),
            ([rnd(["a", "b"]), rnd(["c"]), rnd(["d"]), rnd(["e", "f"])], "churn"),  # two rounds without a new low
            ([rnd(["a", "b", "c"]), rnd(["d", "e"]), rnd(["f", "g"]), rnd(["h"])], "progress"),  # a new low after a stall
        ]:
            self.assertEqual(self.judge(*rounds)["verdict"], verdict, rounds)

    def test_the_two_questions(self):
        for repeat, oscillate in itertools.product([False, True], repeat=2):
            want = "churn" if oscillate or repeat else "uncertain"
            got = self.judge(rnd(["a"]), rnd(["b"]), model=FakeModel(repeat=repeat, oscillate=oscillate))
            self.assertEqual(got["verdict"], want, (repeat, oscillate))
        row = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((row["action"], row["outcome"], row["cost_usd"]), ("churn", "churn", 0.001))

    def test_the_model_reads_the_last_rounds_cut_to_size(self):
        model = FakeModel()
        self.judge(*[rnd([f"finding {i}"] * (3 if i < 7 else i - 6), diff=f"diff {i} " + "x" * 9000) for i in range(1, 9)], model=model)
        [text] = model.texts
        self.assertNotIn("ROUND 2\n", text)
        self.assertIn("EARLIER ROUND 3\nFINDINGS:\n- finding 3", text)
        self.assertIn("CURRENT ROUND 8\nFINDINGS:\n- finding 8", text)
        self.assertLess(len(text), churn.MAX_ROUNDS * (churn.MAX_DIFF_CHARS + 200))

    def test_a_model_failure_is_uncertain_and_logged(self):
        got = self.judge(rnd(["a"]), rnd(["b"]), model=FakeModel(error=RuntimeError("no answer")))
        self.assertEqual(got, {"verdict": "uncertain", "summary": "the check could not run: no answer"})
        self.assertEqual(json.loads(self.log.read_text())["outcome"], "error")

    def test_bad_input_and_a_disabled_role_exit_2(self):
        for stdin in ["private text", "[]", json.dumps({"rounds": [rnd(["a"])]}), json.dumps({"rounds": [rnd(["a"]), rnd("b")]}), json.dumps({"rounds": [rnd(["a"]), {"findings": []}]})]:
            code, out, err = self.run_cli(stdin)
            self.assertEqual((code, out), (2, ""), stdin)
            self.assertNotIn("private text", err)
        raw = json.loads(self.routing.read_text())
        raw["roles"]["churn"] = {**raw["roles"]["quiet"], "status": "disabled", "questions": {
            q: {"instructions": q, "criteria": {"true": "yes", "false": "no"}} for q in churn.QUESTIONS}}
        self.routing.write_text(json.dumps(raw))
        code, _, err = self.run_cli(json.dumps({"rounds": [rnd(["a"]), rnd([])]}))
        self.assertEqual(code, 2)
        self.assertIn("disabled", err)


if __name__ == "__main__":
    unittest.main()
