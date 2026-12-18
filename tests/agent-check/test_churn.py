#!/usr/bin/env python3
"""Tests for `agent-check churn`: the hash and no-op checks, the three-question truth table, the kill switch, capping, logging and input errors.
The CLI runs through main() with a fake classifier in place of OpenRouterDecisionAdapter (no network, a temp state dir); a few tests run the real binary with no key."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "dot_local/bin/executable_agent-check"
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

from agent_check.adapters import cli  # noqa: E402
from agent_check.domain.models import (  # noqa: E402
    ALL_RULES,
    CHURN_MAX_DIFF_CHARS,
    CHURN_MAX_FINDING_CHARS,
    CHURN_MAX_FINDINGS,
    CHURN_Q_FEWER,
    CHURN_Q_OSCILLATE,
    CHURN_Q_REPEAT,
    CHURN_VERDICTS,
    TOGGLEABLE_JUDGES,
    DecisionVerdict,
    ManyVerdict,
)

OFF_LINE = '{"verdict":"uncertain","summary":"skipped-off","source":"off"}'


def rnd(n, findings, diff="x", stat="1 file changed"):
    return {"round": n, "findings": findings, "diff": diff, "diffStat": stat}


def payload(*rounds, kind="review"):
    return {"kind": kind, "rounds": list(rounds)}


class FakeClassifier:
    """Answers by question: `answers` maps repeat/oscillate/fewer to a bool; an Exception value is raised."""

    def __init__(self, repeat=False, oscillate=False, fewer=False):
        self.answers = {CHURN_Q_REPEAT: repeat, CHURN_Q_OSCILLATE: oscillate, CHURN_Q_FEWER: fewer}
        self.calls = []
        self.batch_calls = []

    def classify(self, model, question, text):
        question = question.instructions
        self.calls.append((model, question, text))
        ans = self.answers[question]
        if isinstance(ans, Exception):
            raise ans
        return DecisionVerdict(positive=ans, confidence=0.9 if ans else 0.1, model=model, input_tokens=100, output_tokens=0, cost_usd=0.001)

    def classify_many(self, model, questions, text):
        instrs = [q.instructions for q in questions]
        self.batch_calls.append((model, instrs, text))
        scored = []
        for q in questions:
            self.calls.append((model, q.instructions, text))
            ans = self.answers[q.instructions]
            if isinstance(ans, Exception):
                raise ans
            scored.append((q.id, 0.9 if ans else 0.1))
        return ManyVerdict(
            scores=tuple(s for _, s in scored),
            model=model,
            input_tokens=100,
            output_tokens=0,
            cost_usd=0.001,
            answers=tuple(scored),
            returned_model=model,
        )

    @property
    def questions(self):
        return [q for _, q, _ in self.calls]


class ChurnCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        routing_file = self.root / "system1-routing.json"
        routing_file.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"), encoding="utf-8")
        env = {
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "T3CODE_THREAD_ID": "thread-churn-1",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, argv, stdin="", fake=None):
        """Run main(argv) with the fake classifier. Returns (exit code, stdout, stderr, adapter constructions)."""
        built = []

        def factory(**kw):
            built.append(kw)
            return fake

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "OpenRouterDecisionAdapter", side_effect=factory), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), built

    def churn(self, data, fake=None, *args):
        code, out, err, built = self.run_cli(["churn", *args], json.dumps(data), fake)
        return code, (json.loads(out) if out.strip() else None), err, built

    def rows(self):
        p = self.root / "state/agent-check.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []

    # --- truth table ---------------------------------------------------------------------------------------------------------------------------------

    def test_truth_table_every_row(self):
        data = payload(rnd(1, ["a", "b"], "d1"), rnd(2, ["c"], "d2"))
        table = [
            # repeat, oscillate, fewer -> verdict, questions asked
            (False, True, False, "churn", 2),
            (True, True, False, "churn", 2),
            (False, True, True, "churn", 2),
            (True, True, True, "churn", 2),
            (True, False, False, "churn", 3),
            (True, False, True, "progress", 3),
            (False, False, True, "progress", 3),
            (False, False, False, "uncertain", 3),
        ]
        # Default batch_limit=3 sends all 3 questions in 1 request; batch_limit=1 preserves serial short circuits.
        for repeat, osc, fewer, verdict, asked in table:
            with self.subTest(mode="batched", repeat=repeat, oscillate=osc, fewer=fewer):
                fake = FakeClassifier(repeat, osc, fewer)
                code, out, _, built = self.churn(data, fake)
                self.assertEqual(code, 0)
                self.assertEqual((out["verdict"], out["source"]), (verdict, "model"))
                self.assertIn(out["verdict"], CHURN_VERDICTS)
                self.assertTrue(out["summary"])
                self.assertEqual(len(fake.batch_calls), 1)
                self.assertEqual(fake.questions, [CHURN_Q_REPEAT, CHURN_Q_OSCILLATE, CHURN_Q_FEWER])
                self.assertEqual(len(built), 1)

        routing_path = self.root / "system1-routing.json"
        cfg = json.loads(routing_path.read_text(encoding="utf-8"))
        cfg["roles"]["churn"]["batch_limit"] = 1
        routing_path.write_text(json.dumps(cfg), encoding="utf-8")
        for repeat, osc, fewer, verdict, asked in table:
            with self.subTest(mode="serial", repeat=repeat, oscillate=osc, fewer=fewer):
                fake = FakeClassifier(repeat, osc, fewer)
                code, out, _, built = self.churn(data, fake)
                self.assertEqual(code, 0)
                self.assertEqual((out["verdict"], out["source"]), (verdict, "model"))
                self.assertEqual(len(fake.batch_calls), asked)
                self.assertEqual(fake.questions, [CHURN_Q_REPEAT, CHURN_Q_OSCILLATE, CHURN_Q_FEWER][:asked])
                self.assertEqual(len(built), 1)

    def test_default_model_and_timeout_reach_the_adapter_and_the_questions(self):
        fake = FakeClassifier()
        _, _, _, built = self.churn(payload(rnd(1, ["a"]), rnd(2, ["b"])), fake, "--timeout", "3")
        self.assertEqual(built, [{"timeout_s": 3.0}])
        self.assertEqual({m for m, _, _ in fake.calls}, {"liquid/d1.3-ultra-20261130"})

    # --- step 0 --------------------------------------------------------------------------------------------------------------------------------------

    def test_same_findings_as_an_earlier_round_is_churn_without_the_model(self):
        fake = FakeClassifier()
        # whitespace and order do not matter
        data = payload(rnd(1, ["Fix  the\nlogin bug", "add tests"]), rnd(2, ["other"]), rnd(3, ["add  tests", "Fix the login bug"]))
        code, out, _, built = self.churn(data, fake)
        self.assertEqual((code, out["verdict"], out["source"]), (0, "churn", "hash"))
        self.assertEqual(fake.calls, [])
        self.assertEqual(built, [], "no adapter, so no key lookup")

    def test_a_b_a_oscillation_over_three_rounds_is_caught_by_the_hash(self):
        fake = FakeClassifier(fewer=True)
        a, b = ["use tabs"], ["use spaces"]
        data = payload(rnd(1, a, "-spaces +tabs"), rnd(2, b, "-tabs +spaces"), rnd(3, a, "-spaces +tabs"))
        _, out, _, _ = self.churn(data, fake)
        self.assertEqual((out["verdict"], out["source"]), ("churn", "hash"))
        self.assertIn("round 1", out["summary"])
        self.assertEqual(fake.calls, [])

    def test_empty_current_diff_with_findings_is_churn_no_op_without_the_model(self):
        fake = FakeClassifier()
        data = payload(rnd(1, ["a"], "some diff"), rnd(2, ["b"], " \n\t "))
        code, out, _, built = self.churn(data, fake)
        self.assertEqual((code, out["verdict"], out["source"]), (0, "churn", "no-op"))
        self.assertEqual((fake.calls, built), ([], []))

    def test_hash_wins_over_no_op(self):
        _, out, _, _ = self.churn(payload(rnd(1, ["a"]), rnd(2, ["a"], "")), FakeClassifier())
        self.assertEqual(out["source"], "hash")

    def test_no_findings_left_is_not_churn_by_hash_or_no_op(self):
        fake = FakeClassifier(fewer=True)
        _, out, _, _ = self.churn(payload(rnd(1, []), rnd(2, [], "")), fake)
        self.assertEqual(out["source"], "model")
        self.assertEqual(len(fake.calls), 3)

    # --- errors --------------------------------------------------------------------------------------------------------------------------------------

    def test_classifier_error_and_timeout_are_uncertain_exit_0(self):
        for exc in (RuntimeError("openrouter HTTP 500 sk-or-v1-secretsecret12345"), TimeoutError("read timed out")):
            with self.subTest(exc=type(exc).__name__):
                fake = FakeClassifier(repeat=exc)
                code, out, _, _ = self.churn(payload(rnd(1, ["a"]), rnd(2, ["b"])), fake)
                self.assertEqual((code, out["verdict"], out["source"]), (0, "uncertain", "error"))
                row = self.rows()[-1]
                self.assertEqual((row["action"], row["rule"], row["outcome"]), ("churn", "churn-judge", "error"))
                self.assertTrue(row["error"])
                self.assertNotIn("secretsecret", json.dumps(row) + json.dumps(out))

    def test_an_error_on_a_later_question_is_uncertain(self):
        fake = FakeClassifier(repeat=True, fewer=RuntimeError("boom"))
        _, out, _, _ = self.churn(payload(rnd(1, ["a"]), rnd(2, ["b"])), fake)
        self.assertEqual((out["verdict"], out["source"]), ("uncertain", "error"))

    def test_a_missing_key_when_the_adapter_is_built_is_uncertain_exit_0(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "OpenRouterDecisionAdapter", side_effect=RuntimeError("no key")), mock.patch.object(
            sys, "stdin", io.StringIO(json.dumps(payload(rnd(1, ["a"]), rnd(2, ["b"]))))
        ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["churn"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["source"], "error")

    def test_missing_answer_is_uncertain(self):
        class Empty:
            def classify(self, model, question, text):
                return None

        _, out, _, _ = self.churn(payload(rnd(1, ["a"]), rnd(2, ["b"])), Empty())
        self.assertEqual((out["verdict"], out["source"]), ("uncertain", "error"))

    # --- capping -------------------------------------------------------------------------------------------------------------------------------------

    def test_model_input_is_capped_and_diff_stat_is_whole_and_secrets_are_scrubbed(self):
        stat = "\n".join(f" file{i}.py | {i} +" for i in range(500))
        big = [f"finding {i} " + "z" * 2000 for i in range(CHURN_MAX_FINDINGS + 30)]
        rounds = [rnd(i, big[: 5 + i] if i < 9 else ["fresh " + "q" * 3000, "key sk-or-v1-abcdefabcdef123456"], "d" * 50000 + str(i), stat) for i in range(1, 10)]
        fake = FakeClassifier(fewer=True)
        _, out, _, _ = self.churn(payload(*rounds), fake)
        self.assertEqual(out["source"], "model")
        text = fake.calls[0][2]
        self.assertTrue(all(c[2] == text for c in fake.calls))
        self.assertIn(stat, text, "diffStat is kept whole")
        self.assertNotIn("d" * (CHURN_MAX_DIFF_CHARS + 1), text)
        self.assertNotIn("z" * (CHURN_MAX_FINDING_CHARS + 1), text)
        self.assertNotIn("q" * (CHURN_MAX_FINDING_CHARS + 1), text)
        self.assertNotIn("sk-or-v1-abcdef", text)
        self.assertIn("[REDACTED]", text)
        self.assertEqual(text.count("EARLIER ROUND"), 5, "only the last six rounds")
        self.assertEqual(text.count("CURRENT ROUND"), 1)
        # 6 rounds, each bounded: findings + diff + stat
        per_round = CHURN_MAX_FINDINGS * (CHURN_MAX_FINDING_CHARS + 10) + CHURN_MAX_DIFF_CHARS + len(stat) + 200
        self.assertLess(len(text), 6 * per_round)

    def test_findings_beyond_the_cap_are_left_out_of_the_model_text(self):
        many = [f"issue-{i:03d}" for i in range(CHURN_MAX_FINDINGS + 10)]
        fake = FakeClassifier()
        self.churn(payload(rnd(1, ["old"]), rnd(2, many)), fake)
        text = fake.calls[0][2]
        self.assertIn("issue-000", text)
        self.assertIn(f"issue-{CHURN_MAX_FINDINGS - 1:03d}", text)
        self.assertNotIn(f"issue-{CHURN_MAX_FINDINGS:03d}", text)
        self.assertIn("(and 10 more)", text)

    # --- log -----------------------------------------------------------------------------------------------------------------------------------------

    def test_one_log_row_per_call_with_tokens_and_cost(self):
        self.churn(payload(rnd(1, ["a"]), rnd(2, ["b"])), FakeClassifier(fewer=True))
        self.churn(payload(rnd(1, ["a"]), rnd(2, ["a"])), FakeClassifier())
        model_row, hash_row = self.rows()
        self.assertEqual((model_row["action"], model_row["rule"], model_row["outcome"], model_row["playbook_id"]), ("churn", "churn-judge", "progress", ""))
        self.assertEqual((model_row["model"], model_row["input_tokens"], model_row["cost_usd"], model_row["session"]), ("liquid/d1.3-ultra-20261130", 100, 0.001, "thread-churn-1"))
        self.assertEqual((hash_row["outcome"], hash_row["input_tokens"], hash_row["cost_usd"]), ("churn", 0, 0.0))
        raw = (self.root / "state/agent-check.jsonl").read_text()
        self.assertNotIn('"a"', raw)

    # --- bad input -----------------------------------------------------------------------------------------------------------------------------------

    def test_malformed_input_exits_2_and_logs_invalid_arg(self):
        good = rnd(1, ["a"])
        bad = [
            "{not json",
            "[]",
            json.dumps({"rounds": []}),
            json.dumps(payload(good, good, kind="other")),
            json.dumps(payload(good)),  # one round
            json.dumps({"kind": "plan", "rounds": "x"}),
            json.dumps(payload(good, "x")),
            json.dumps(payload(good, {**good, "round": "2"})),
            json.dumps(payload(good, {**good, "round": True})),
            json.dumps(payload(good, {**good, "findings": "a"})),
            json.dumps(payload(good, {**good, "findings": [1]})),
            json.dumps(payload(good, {**good, "diff": 5})),
            json.dumps(payload(good, {k: v for k, v in good.items() if k != "diffStat"})),
        ]
        for text in bad:
            with self.subTest(text=text[:60]):
                fake = FakeClassifier()
                code, out, err, built = self.run_cli(["churn"], text, fake)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("churn", err)
                self.assertEqual((fake.calls, built), ([], []))
                self.assertEqual(self.rows()[-1]["outcome"], "invalid-arg")

    def test_unapproved_model_exits_2(self):
        code, out, err, built = self.run_cli(["churn", "--model", "openai/gpt-5"], json.dumps(payload(rnd(1, ["a"]), rnd(2, ["b"]))), FakeClassifier())
        self.assertEqual((code, out, built), (2, "", []))
        self.assertIn("unapproved", err)

    # --- kill switch ---------------------------------------------------------------------------------------------------------------------------------

    def test_off_prints_exactly_the_skipped_line_and_builds_no_adapter(self):
        self.assertEqual(self.run_cli(["mode", "churn-judge", "off"])[0], 0)
        fake = FakeClassifier()
        code, out, err, built = self.run_cli(["churn"], json.dumps(payload(rnd(1, ["a"]), rnd(2, ["a"]))), fake)
        self.assertEqual((code, err, built, fake.calls), (0, "", [], []))
        self.assertEqual(json.loads(out), {"verdict": "uncertain", "summary": "skipped-off", "source": "off"})
        self.assertEqual(out, OFF_LINE + "\n")
        self.assertEqual(self.rows()[-1]["outcome"], "skipped-off")
        # off needs no input at all
        code, out, _, _ = self.run_cli(["churn"], "garbage", None)
        self.assertEqual((code, json.loads(out)["source"]), (0, "off"))

    def test_other_modes_leave_the_judge_on_and_default_turns_it_back_on(self):
        for mode in ("count", "once", "always"):
            self.run_cli(["mode", "churn-judge", mode])
            _, out, _, _ = self.churn(payload(rnd(1, ["a"]), rnd(2, ["a"])), FakeClassifier())
            self.assertEqual(out["source"], "hash", mode)
        self.run_cli(["mode", "churn-judge", "off"])
        self.assertEqual(self.churn(payload(rnd(1, ["a"]), rnd(2, ["a"])), FakeClassifier())[1]["source"], "off")
        code, out, _, _ = self.run_cli(["mode", "churn-judge", "default"])
        self.assertEqual((code, out.strip()), (0, "reset churn-judge -> default"))
        self.assertEqual(self.churn(payload(rnd(1, ["a"]), rnd(2, ["a"])), FakeClassifier())[1]["source"], "hash")
        row = self.rows()[-2]  # the mode-reset row; the last row is the churn call
        self.assertEqual((row["action"], row["rule"], row["outcome"], row["mode"], row["playbook_id"]), ("mode", "churn-judge", "mode-reset", "always", ""))

    # --- mode status, mode all, bench ----------------------------------------------------------------------------------------------------------------

    def status(self):
        out = self.run_cli(["mode", "status"])[1]
        return dict(line.split("\t") for line in out.splitlines())

    def test_mode_status_shows_churn_judge_when_set_and_the_query_always_works(self):
        self.assertNotIn("churn-judge", self.status())
        self.assertEqual(self.run_cli(["mode", "churn-judge"])[1], "churn-judge\talways\n")
        self.run_cli(["mode", "churn-judge", "off"])
        self.assertEqual(self.status()["churn-judge"], "off")
        self.assertEqual(self.run_cli(["mode", "churn-judge"])[1], "churn-judge\toff\n")
        self.assertEqual(set(self.status()) - {"churn-judge"}, set(ALL_RULES))
        self.run_cli(["mode", "churn-judge", "default"])
        self.assertNotIn("churn-judge", self.status())

    def test_mode_all_never_touches_the_judge_and_the_judge_is_not_a_rule(self):
        self.assertEqual(TOGGLEABLE_JUDGES, {"churn-judge"})
        self.assertNotIn("churn-judge", ALL_RULES)
        self.run_cli(["mode", "churn-judge", "off"])
        code, out, _, _ = self.run_cli(["mode", "all", "count"])
        self.assertEqual(code, 0)
        self.assertNotIn("churn-judge", out)
        self.assertEqual(self.status()["churn-judge"], "off")
        self.run_cli(["mode", "all", "default"])
        self.assertEqual(self.status()["churn-judge"], "off")
        self.assertEqual(self.run_cli(["mode", "churn-judge", "default"])[0], 0)
        self.assertNotIn("churn-judge", self.status())
        # a rule's saved mode is never read as the judge's
        self.assertEqual(self.run_cli(["mode", "no-such-judge", "off"])[0], 2)

    def test_bench_rejects_the_judge_as_a_rule(self):
        gold = self.root / "gold.jsonl"
        gold.write_text(json.dumps({"text": "t", "expected": True}) + "\n")
        fake = FakeClassifier()
        code, _, err, _ = self.run_cli(["bench", "--rule", "churn-judge", "--gold", str(gold)], "", fake)
        self.assertEqual(code, 2)
        self.assertEqual(fake.calls, [])


class ChurnBinaryTests(unittest.TestCase):
    """The real binary with no key and no network: step 0 and `off` need neither."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        routing_file = root / "system1-routing.json"
        routing_file.write_text((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if k != "OPENROUTER_API_KEY"}
        self.env.update(
            AGENT_OPS_STATE_DIR=str(root / "state"),
            AGENT_OPS_LOG=str(root / "state/agent-check.jsonl"),
            AGENT_HARNESS_GUARD_LOG=str(root / "state/guard.jsonl"),
            AGENT_CHECK_DISABLE_OP="1",
            AGENT_CHECK_ALLOW_TEST_LOOPBACK="1",
            AGENT_CHECK_ROUTING_FILE=str(routing_file),
            OPENROUTER_API_BASE="http://127.0.0.1:9/api/v1/systemone",
        )

    def run_bin(self, *args, stdin=None):
        return subprocess.run([str(CLI), *args], env=self.env, input=stdin, capture_output=True, text=True, timeout=10)

    def test_hash_and_no_op_decide_with_no_key(self):
        r = self.run_bin("churn", stdin=json.dumps(payload(rnd(1, ["a"]), rnd(2, ["a"]))))
        self.assertEqual((r.returncode, json.loads(r.stdout)["source"]), (0, "hash"), r.stderr)
        r = self.run_bin("churn", stdin=json.dumps(payload(rnd(1, ["a"]), rnd(2, ["b"], ""))))
        self.assertEqual((r.returncode, json.loads(r.stdout)["source"]), (0, "no-op"), r.stderr)

    def test_off_works_with_no_key_and_the_exact_stdout(self):
        self.assertEqual(self.run_bin("mode", "churn-judge", "off").returncode, 0)
        r = self.run_bin("churn", stdin=json.dumps(payload(rnd(1, ["a"]), rnd(2, ["b"]))))
        self.assertEqual((r.returncode, r.stdout), (0, OFF_LINE + "\n"), r.stderr)

    def test_model_needed_and_no_key_is_uncertain_error_exit_0(self):
        r = self.run_bin("churn", stdin=json.dumps(payload(rnd(1, ["a"]), rnd(2, ["b"]))))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["verdict"], out["source"]), ("uncertain", "error"))

    def test_bad_input_exits_2(self):
        r = self.run_bin("churn", stdin=json.dumps(payload(rnd(1, ["a"]))))
        self.assertEqual((r.returncode, r.stdout), (2, ""))


if __name__ == "__main__":
    unittest.main()
