#!/usr/bin/env python3
"""The design-principles table rules (dot_local/share/agent-harness/principles/principles_table.ts): the section list, cites, one reviewer's table and the record check
the gate and `change` share. Node runs the real module through tests/t3-workflows/ts_loader.js; each case is a JSON call and its answer.

    python3 tests/t3-workflows/test_principles_table.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE = HERE.parents[1] / "dot_local/share/agent-harness/principles/principles_table.ts"
LOADER = HERE / "ts_loader.js"

DRIVER = r"""
const { loadTs } = require(process.argv[1]);
const m = loadTs(process.argv[2]);
const calls = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const out = calls.map(([fn, args]) => m[fn](...args));
process.stdout.write(JSON.stringify(out));
"""

PATHS = ["dot_t3/workflows/merge-gate.ts", "dot_t3/workflows/change.ts", "README.md"]
SECTIONS = [1, 2, 3]


def run(calls):
    p = subprocess.run(
        ["node", "-e", DRIVER, str(LOADER), str(MODULE)],
        input=json.dumps(calls), capture_output=True, text=True, timeout=120,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr)
    return json.loads(p.stdout)


def row(section, result="pass", evidence="README.md:1", **extra):
    return {"section": section, "result": result, "evidence": evidence, **extra}


def full(evidence="README.md:1"):
    return [row(s, evidence=evidence) for s in SECTIONS]


def entry(name="rev", head="h1", rnd=1, principles=None, role="diff", noReply=False):
    e = {"name": name, "role": role, "head": head, "round": rnd, "principles": principles}
    if noReply:
        e["noReply"] = True
    return e


class SectionsAndCites(unittest.TestCase):
    def test_sections_come_from_numbered_headings_only(self):
        md = "# T\n## 1. One\ntext\n### 2. Not a section\n## 3. Three\n## 3. Three again\n"
        self.assertEqual(run([["sectionsOf", [md]]]), [[1, 3]])

    def test_required_sections_are_the_union_so_deleting_one_does_not_shrink(self):
        main = "## 1. A\n## 2. B\n## 3. C\n"
        head = "## 1. A\n## 3. C\n"
        self.assertEqual(run([["requiredSections", [main, head]]]), [[1, 2, 3]])
        self.assertEqual(run([["requiredSections", [main, None]]]), [[1, 2, 3]])

    def test_cite_forms(self):
        got = run([
            ["citesOf", ["dot_t3/workflows/merge-gate.ts:12-20"]],
            ["citesOf", ["./README.md:3"]],
            ["citesOf", ["run:abc123def"]],
            ["citesOf", ["gha:12345"]],
        ])
        self.assertEqual(got[0]["files"], [{"path": "dot_t3/workflows/merge-gate.ts", "from": 12, "to": 20}])
        self.assertEqual(got[1]["files"], [{"path": "README.md", "from": 3, "to": 3}])
        self.assertEqual(got[2]["runs"], ["run:abc123def"])
        self.assertEqual(got[3]["runs"], ["gha:12345"])

    def test_urls_and_clock_times_are_not_cites(self):
        got = run([
            ["citesOf", ["see https://github.com:443/cartwmic/dotfiles/pull/1 at 10:30"]],
            ["citesOf", ["run:abc"]],
        ])
        self.assertEqual(got[0], {"files": [], "runs": [], "bad": []})
        self.assertEqual(got[1]["runs"], [])

    def test_absolute_and_parent_paths_are_bad(self):
        got = run([["citesOf", ["a/../b.ts:3"]]])
        self.assertEqual(got[0]["files"], [])
        self.assertEqual(got[0]["bad"], ["a/../b.ts:3"])


class OneTable(unittest.TestCase):
    def test_no_field_is_no_table(self):
        c = run([["checkTable", [None, SECTIONS, PATHS]]])[0]
        self.assertEqual(c["reason"], "no-table")
        self.assertFalse(c["ok"])

    def test_complete_pass_table_is_ok(self):
        c = run([["checkTable", [full("README.md:1"), SECTIONS, PATHS]]])[0]
        self.assertTrue(c["ok"], c)

    def test_missing_row_is_incomplete_and_named(self):
        rows = [row(1), row(2)]
        c = run([["checkTable", [rows, SECTIONS, PATHS]]])[0]
        self.assertEqual(c["reason"], "incomplete")
        self.assertEqual(c["missing"], [3])

    def test_pass_without_cite_is_bad(self):
        rows = [row(1), row(2), row(3, evidence="looks fine to me")]
        c = run([["checkTable", [rows, SECTIONS, PATHS]]])[0]
        self.assertEqual(c["reason"], "incomplete")
        self.assertEqual(c["badEvidence"], [3])

    def test_cited_file_absent_at_head_is_refused(self):
        rows = [row(1), row(2), row(3, evidence="dot_t3/gone.ts:4")]
        c = run([["checkTable", [rows, SECTIONS, PATHS]]])[0]
        self.assertEqual(c["reason"], "missing-file")
        self.assertEqual(c["missingFiles"], ["dot_t3/gone.ts"])

    def test_na_needs_one_line_reason(self):
        ok = [row(1), row(2), row(3, "n/a", "docs only, no code path")]
        bad = [row(1), row(2), row(3, "n/a", "")]
        multi = [row(1), row(2), row(3, "n/a", "one\ntwo")]
        got = run([["checkTable", [ok, SECTIONS, PATHS]], ["checkTable", [bad, SECTIONS, PATHS]], ["checkTable", [multi, SECTIONS, PATHS]]])
        self.assertTrue(got[0]["ok"])
        self.assertEqual(got[1]["badEvidence"], [3])
        self.assertEqual(got[2]["badEvidence"], [3])

    def test_fail_row_is_blocking_and_names_missing_parts(self):
        rows = [row(1), row(2), row(3, "fail", "README.md:2")]
        c = run([["checkTable", [rows, SECTIONS, PATHS]]])[0]
        self.assertEqual(c["reason"], "fail-row")
        self.assertEqual(c["failRows"], [3])
        self.assertIn("missing obligation and consequence", c["findings"][0])

    def test_duplicate_and_unknown_rows_are_incomplete(self):
        rows = full() + [row(9)]
        c = run([["checkTable", [rows, SECTIONS, PATHS]]])[0]
        self.assertEqual(c["reason"], "incomplete")
        self.assertIn(9, c["extra"])


class RecordCheck(unittest.TestCase):
    def check(self, reviews, history=(), head="h1"):
        return run([["checkRecordTables", [reviews, list(history), head, SECTIONS, PATHS]]])[0]

    def test_clean_last_round_passes(self):
        self.assertTrue(self.check([entry(principles=full())])["ok"])

    def test_failing_table_in_history_on_same_head_refuses_even_with_clean_last_round(self):
        # The owner's case: a same-head re-round must not hide an earlier failing table.
        bad = [row(1), row(2), row(3, "fail", "README.md:2", obligation="o", consequence="c")]
        c = self.check([entry(principles=full())], [entry(rnd=1, principles=bad)])
        self.assertFalse(c["ok"])
        self.assertIn("round 1 of history", c["reasons"][0])

    def test_incomplete_table_in_history_on_same_head_refuses(self):
        c = self.check([entry(principles=full())], [entry(rnd=1, principles=[row(1)])])
        self.assertFalse(c["ok"])

    def test_no_reply_in_history_is_skipped_only_there(self):
        self.assertTrue(self.check([entry(principles=full())], [entry(rnd=1, noReply=True)])["ok"])
        c = self.check([entry(principles=None, noReply=True)])
        self.assertFalse(c["ok"])

    def test_history_on_an_older_head_is_ignored(self):
        old = [row(1, "fail", "README.md:2", obligation="o", consequence="c"), row(2), row(3)]
        self.assertTrue(self.check([entry(principles=full())], [entry(head="old", rnd=1, principles=old)])["ok"])

    def test_last_round_on_another_head_refuses(self):
        c = self.check([entry(head="old", principles=full())])
        self.assertFalse(c["ok"])
        self.assertIn("no diff reviewer review on head h1", c["reasons"][0])

    def test_table_outside_diff_role_counts_for_nothing(self):
        c = self.check([entry(role="intent", principles=full())])
        self.assertFalse(c["ok"])

    def test_empty_record_refuses(self):
        self.assertFalse(self.check([])["ok"])


if __name__ == "__main__":
    unittest.main()
