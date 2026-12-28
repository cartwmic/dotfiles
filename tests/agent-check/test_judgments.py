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

    def test_the_same_message_and_its_correction_preserve_evidence(self):
        row = dict(message_id="before", sentence="Installed.", evidence_at_time="receipt")
        key = add_case(self.book, row)
        other = add_case(self.book, dict(message_id="before", sentence="Installed.", start_byte=0,
                                         corrections={"later": "missing"}, evidence_at_time=""))
        self.assertEqual(key, other)
        self.assertEqual(self.book["cases"][key]["evidence_at_time"], "receipt")
        self.assertIn("later", self.book["cases"][key]["corrections"])

    def test_a_unique_quote_without_an_offset_matches_its_citation_in_either_order(self):
        passage = dict(message_id="reply", sentence="Middle.", evidence_at_time="before")
        citation = dict(passage, start_byte=57, corrections={"later": "correction"})
        for first, second in ((passage, citation), (citation, passage)):
            book = {}
            cid = add_case(book, dict(first))
            self.assertEqual(add_case(book, dict(second)), cid)
            self.assertEqual(book["cases"][cid]["start_byte"], 57)
            self.assertIn("later", book["cases"][cid]["corrections"])
            self.assertNotEqual(add_case(book, dict(passage, start_byte=105)), cid)
            with self.assertRaises(ValueError):
                add_case(book, dict(passage))

    def test_more_unseen_examples_do_not_revoke_an_unchanged_approval(self):
        score = finish_score(self.book, "first", self.answers)
        score.update(use="live", approval="yes")
        row = next(iter(self.book["cases"].values()))
        add_case(self.book, dict(row, sentence="New", message_id="another", owner_message="new"))
        self.assertTrue(permission(self.book, "reader", "first"))
        row["verdict"] = not row["verdict"]
        self.assertFalse(permission(self.book, "reader", "first"))

    def test_scored_examples_are_spent_even_after_a_version_change(self):
        finish_score(self.book, "first", self.answers)
        with self.assertRaises(ValueError):
            finish_score(self.book, "second", self.answers)

    def test_two_missed_versions_pause_but_no_answer_or_repeat_does_not(self):
        wrong = dict.fromkeys(self.answers, False)
        self.assertEqual(finish_score(self.book, "one", wrong)["missed"], 1)
        with self.assertRaises(ValueError):
            finish_score(self.book, "one", wrong)
        with self.assertRaises(ValueError):
            finish_score(self.book, "failed", {})
        self.assertFalse(permission(self.book, "reader", "two"))
        more = {}
        for row in list(self.book["cases"].values()):
            new = {k: v + " new" if k in ("sentence", "message_id", "owner_message") else v for k, v in row.items()}
            more[add_case(self.book, new)] = False
        finish_score(self.book, "one", more)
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


if __name__ == "__main__":
    unittest.main()
