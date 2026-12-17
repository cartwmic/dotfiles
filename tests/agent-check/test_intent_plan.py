#!/usr/bin/env python3
"""Pure tests for `agent-check intent --kind plan`: the plan text, the requirement splitter, the naming step with a fake classifier, and classify_many's argument checks.

The black-box tests (the real CLI against a stub server) are in test_agent_check.py."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

from agent_check.adapters.openrouter import OpenRouterDecisionAdapter  # noqa: E402
from agent_check.domain.models import (  # noqa: E402
    INTENT_PLAN_HEADING,
    ManyVerdict,
    plan_state_text,
    quote_text,
    requirement_question,
    split_requirements,
)
from agent_check.usecases.engine import name_refused_requirement, run_bench, run_intent_check  # noqa: E402


class FakeMany:
    """A classifier whose classify_many scores each question by a function of its text; `fail_on` is the (1-based) call that raises."""

    def __init__(self, score_of, fail_on=None):
        self.score_of, self.fail_on, self.calls = score_of, fail_on, []

    def classify_many(self, model, questions, text):
        instrs = [q.instructions if hasattr(q, "instructions") else q for q in questions]
        self.calls.append((instrs, text))
        if self.fail_on == len(self.calls):
            raise RuntimeError("boom")
        ans = []
        for i, q in enumerate(questions):
            qid = q.id if hasattr(q, "id") else f"q{i + 1}"
            ins = q.instructions if hasattr(q, "instructions") else q
            ans.append((qid, self.score_of(ins)))
        return ManyVerdict(tuple(s for _, s in ans), model, 100, 0, 0.001, answers=tuple(ans))


def lines(n):
    return "\n".join(f"Requirement number {i:02d} must hold everywhere." for i in range(1, n + 1))


class PlanTextTests(unittest.TestCase):
    def test_the_plan_text_has_three_labels_and_the_plan_is_added_exactly_as_given(self):
        self.assertEqual(INTENT_PLAN_HEADING, "PLAN (a proposal; nothing is built yet)")
        self.assertEqual(
            plan_state_text("owner", "asks", "plan body\n"),
            "OWNER INTENT:\nowner\n\nBRIEF / ASKS:\nasks\n\nPLAN (a proposal; nothing is built yet):\nplan body\n",
        )
        self.assertEqual(plan_state_text("o", "a", "p"), "OWNER INTENT:\no\n\nBRIEF / ASKS:\na\n\nPLAN (a proposal; nothing is built yet):\np")

    def test_the_requirement_question_quotes_one_requirement_and_asks_the_plan_question(self):
        q = requirement_question("Do the thing.")
        self.assertTrue(q.startswith('One requirement of the brief: "Do the thing."\n'))
        self.assertIn("Does the plan leave this requirement out, or go against it?", q)
        self.assertIn("a routine step the plan leaves unstated is not left out.", q)

    def test_quote_text_is_the_first_120_chars_on_one_line(self):
        self.assertEqual(quote_text("a  b\n c"), "a b c")
        self.assertEqual(quote_text("x" * 300), "x" * 120)


class SplitRequirementsTests(unittest.TestCase):
    def test_lines_and_sentences_of_25_chars_or_more_with_bullets_stripped(self):
        owner = "1. Build the gate for plans only.\n- Keep the delivered path as it is; Do not change merge-gate. Short.\n* Ship it today please sir now"
        got = split_requirements(owner, "")
        self.assertEqual(
            got,
            ["Build the gate for plans only.", "Keep the delivered path as it is;", "Do not change merge-gate.", "Ship it today please sir now"],
        )

    def test_a_sentence_must_start_with_a_capital_or_an_opening_mark_to_split(self):
        self.assertEqual(split_requirements("Keep the plan simple. then keep it short and plain.", ""), ["Keep the plan simple. then keep it short and plain."])

    def test_the_rules_for_this_change_label_is_a_line_break_not_a_requirement(self):
        got = split_requirements("Fix the gate so good plans pass. Rules for this change: Do not touch merge-gate at all.", "")
        self.assertEqual(got, ["Fix the gate so good plans pass.", "Do not touch merge-gate at all."])

    def test_duplicates_are_dropped_and_the_cap_is_forty(self):
        text = lines(5) + "\n" + lines(5)
        self.assertEqual(len(split_requirements(text, "")), 5)
        self.assertEqual(len(split_requirements(lines(60), "")), 40)
        self.assertEqual(split_requirements(lines(60), "")[39], "Requirement number 40 must hold everywhere.")

    def test_the_asks_count_too_and_a_placeholder_does_not(self):
        self.assertEqual(split_requirements("", "(none provided)"), [])
        self.assertEqual(
            split_requirements("Owner states this requirement clearly.", "Ask states that requirement clearly."),
            ["Owner states this requirement clearly.", "Ask states that requirement clearly."],
        )


class NamingTests(unittest.TestCase):
    def test_the_top_scorer_is_named_with_its_index_total_and_score(self):
        fake = FakeMany(lambda q: 0.9 if "number 07" in q else 0.2)
        res = name_refused_requirement(classifier=fake, model="m", owner=lines(18), asks="", text="STATE")
        self.assertEqual((res.named.index, res.named.total, res.named.score), (7, 18, 0.9))
        self.assertEqual(res.named.text, "Requirement number 07 must hold everywhere.")
        self.assertEqual([len(c[0]) for c in fake.calls], [16, 2])
        self.assertTrue(all(c[1] == "STATE" for c in fake.calls))
        self.assertEqual((res.input_tokens, res.cost_usd), (200, 0.002))

    def test_a_tie_names_the_first(self):
        res = name_refused_requirement(classifier=FakeMany(lambda q: 0.5), model="m", owner=lines(20), asks="", text="S")
        self.assertEqual(res.named.index, 1)

    def test_sixty_requirements_are_forty_in_three_batches(self):
        fake = FakeMany(lambda q: 0.1)
        res = name_refused_requirement(classifier=fake, model="m", owner=lines(60), asks="", text="S")
        self.assertEqual([len(c[0]) for c in fake.calls], [16, 16, 8])
        self.assertEqual(res.named.total, 40)

    def test_nothing_to_ask_makes_no_call_and_names_nothing(self):
        fake = FakeMany(lambda q: 0.9)
        res = name_refused_requirement(classifier=fake, model="m", owner="short", asks="(none provided)", text="S")
        self.assertIsNone(res.named)
        self.assertEqual(fake.calls, [])

    def test_a_failing_batch_means_no_name_but_the_finished_batches_are_counted(self):
        fake = FakeMany(lambda q: 0.9, fail_on=2)
        res = name_refused_requirement(classifier=fake, model="m", owner=lines(20), asks="", text="S")
        self.assertIsNone(res.named)
        self.assertEqual((res.input_tokens, res.cost_usd), (100, 0.001))

    def test_a_wrong_number_of_answers_is_a_failure(self):
        class Short(FakeMany):
            def classify_many(self, model, questions, text):
                return ManyVerdict((0.9,), model, 5, 0, 0.0)

        res = name_refused_requirement(classifier=Short(lambda q: 0), model="m", owner=lines(20), asks="", text="S")
        self.assertIsNone(res.named)


class ClassifyManyArgumentTests(unittest.TestCase):
    def test_zero_and_more_than_sixteen_questions_are_refused_before_any_request(self):
        adapter = OpenRouterDecisionAdapter(api_key="sk-or-v1-test-k", api_base="http://127.0.0.1:1/api/v1/systemone", allow_loopback=True)
        for n in (0, 17):
            with self.assertRaises(ValueError):
                adapter.classify_many("liquid/d1.3-ultra-20261130", ["q"] * n, "text")


class EngineKindArgumentTests(unittest.TestCase):
    def test_unknown_kinds_are_value_errors(self):
        common = dict(model="liquid/d1.3-ultra-20261130", classifier=None, state=None, log=None, now_utc=lambda: "", now_ms=lambda: 0, new_id=lambda: "x")
        with self.assertRaises(ValueError):
            run_intent_check(owner_messages="o", asks_text="a", diff_stat="d", session=None, turn_key="k", kind="draft", **common)
        with self.assertRaises(ValueError):
            run_bench(rule="intent-preservation", samples=[], promote=False, session=None, kind="draft", **common)
        with self.assertRaises(ValueError):
            run_bench(rule="claim-check", samples=[], promote=False, session=None, kind="plan", **common)


if __name__ == "__main__":
    unittest.main()
