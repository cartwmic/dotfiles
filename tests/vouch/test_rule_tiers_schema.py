#!/usr/bin/env python3
"""The optional `judge` and `paved_road` keys of a rule-tiers sidecar entry, checked by the real schema_problems.

    python3 -u tests/vouch/test_rule_tiers_schema.py

A pure test: plain dicts go in, and the list schema_problems returns is compared with an exact expected list. No file is read or written.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rule_tiers  # noqa: E402

GOOD_JUDGE = {"question": "Does the diff keep the rule?", "evidence": "the pull request diff"}


def base():
    """A sidecar that passes schema_problems: every top-level key, and one rule entry with every required entry key."""
    return {
        "version": 1,
        "definition": "test",
        "max_lag": 0,
        "max_principle_lag": 0,
        "notes": {},
        "rules": [
            {
                "id": "T-ONE",
                "file": "seats/example.md",
                "kind": "paragraph",
                "text_sha256": "a" * 64,
                "actual": 4,
                "should_be": 4,
                "enforcer": None,
                "audit_id": None,
            }
        ],
    }


# (case name, keys added to the rule entry, the exact list schema_problems must return)
ROWS = [
    ("no judge", {}, []),
    ("valid judge", {"judge": GOOD_JUDGE}, []),
    ("judge is a string", {"judge": "a question"}, [
        "sidecar rule T-ONE: judge must be an object with keys evidence, question (got 'a question')",
    ]),
    ("judge is a list", {"judge": ["question", "evidence"]}, [
        "sidecar rule T-ONE: judge must be an object with keys evidence, question (got ['question', 'evidence'])",
    ]),
    ("judge missing question", {"judge": {"evidence": "e"}}, [
        "sidecar rule T-ONE: judge missing key(s) question",
    ]),
    ("judge missing evidence", {"judge": {"question": "q"}}, [
        "sidecar rule T-ONE: judge missing key(s) evidence",
    ]),
    ("judge is an empty object", {"judge": {}}, [
        "sidecar rule T-ONE: judge missing key(s) evidence, question",
    ]),
    ("judge has an unknown key", {"judge": {"question": "q", "evidence": "e", "extra": "x"}}, [
        "sidecar rule T-ONE: judge has unknown key(s) extra",
    ]),
    ("judge question is blank", {"judge": {"question": "  ", "evidence": "e"}}, [
        "sidecar rule T-ONE: judge.question must be a nonblank string (got '  ')",
    ]),
    ("judge evidence is the number 1", {"judge": {"question": "q", "evidence": 1}}, [
        "sidecar rule T-ONE: judge.evidence must be a nonblank string (got 1)",
    ]),
    ("judge evidence is None", {"judge": {"question": "q", "evidence": None}}, [
        "sidecar rule T-ONE: judge.evidence must be a nonblank string (got None)",
    ]),
    ("valid paved_road beside a valid judge", {"paved_road": "python3 -m unittest", "judge": GOOD_JUDGE}, []),
    ("blank paved_road beside a valid judge", {"paved_road": "  ", "judge": GOOD_JUDGE}, [
        "sidecar rule T-ONE: paved_road must be a nonblank string (got '  ')",
    ]),
    ("valid paved_road beside a bad judge", {"paved_road": "python3 -m unittest", "judge": "a question"}, [
        "sidecar rule T-ONE: judge must be an object with keys evidence, question (got 'a question')",
    ]),
    ("judge missing a key and having an unknown key", {"judge": {"question": "q", "extra": "x"}}, [
        "sidecar rule T-ONE: judge missing key(s) evidence",
        "sidecar rule T-ONE: judge has unknown key(s) extra",
    ]),
]


class RuleTiersSchemaJudgeTest(unittest.TestCase):
    def test_base_sidecar_is_valid(self):
        self.assertEqual(rule_tiers.schema_problems(base()), [])

    def test_judge_and_paved_road_rows(self):
        for name, extra, expected in ROWS:
            with self.subTest(case=name):
                sidecar = base()
                sidecar["rules"][0].update(extra)
                self.assertEqual(rule_tiers.schema_problems(sidecar), expected)


if __name__ == "__main__":
    unittest.main()
