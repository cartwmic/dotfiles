import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness"))
from agent_check.domain.judgments import add_case, finish_score, permission, sample


class Judgments(unittest.TestCase):
    def setUp(self):
        self.book = dict(name="claims", program="reader", question="Supported?")
        self.answers = {}
        for i in (True, False):
            row = dict(message_id=str(i), sentence=f"Sentence {i}", owner_message=f"Answer {i}",
                       question="Supported?", verdict=i, owner_reason="because", split="unseen",
                       previously_seen=False, evidence_at_time="log")
            self.answers[add_case(self.book, row)] = i

    def test_two_missed_versions_pause_but_no_answer_or_repeat_does_not(self):
        wrong = dict.fromkeys(self.answers, False)
        for _ in range(2):
            self.assertEqual(finish_score(self.book, "one", wrong)["missed"], 1)
        with self.assertRaises(ValueError):
            finish_score(self.book, "failed", {})
        self.assertFalse(permission(self.book, "reader", "two"))
        finish_score(self.book, "two", wrong)
        with self.assertRaisesRegex(ValueError, "Whose answers"):
            permission(self.book, "reader", "three")

    def test_each_score_needs_an_agreed_use_and_the_same_definition_and_set(self):
        score = finish_score(self.book, "one", self.answers)
        self.assertFalse(permission(self.book, "reader", "one"))
        score.update(use="live", approval="yes")
        self.assertTrue(permission(self.book, "reader", "one"))
        self.assertFalse(permission(self.book, "reader", "changed"))
        self.book["cases"].popitem()
        self.assertFalse(permission(self.book, "reader", "one"))

    def test_only_the_passage_and_earlier_evidence_are_visible(self):
        row = next(iter(self.book["cases"].values()))
        self.assertEqual(set(sample(row)), {"sentence", "context", "evidence_at_time"})
        with self.assertRaises(ValueError):
            add_case(self.book, {**row, "message_id": "copy", "split": "development"})
        with self.assertRaises(ValueError):
            sample({"evidence_at_time": {"answer": True}})
