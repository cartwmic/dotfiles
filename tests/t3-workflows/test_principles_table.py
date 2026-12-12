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
        self.assertEqual(got[0]["bad"], ["a/../b.ts"])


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

    def test_no_reply_in_history_refuses_too(self):
        # A no-reply entry has no table, so it refuses; the flag only labels it. Intent item 5: every diff review on the head needs a complete table.
        c = self.check([entry(principles=full())], [entry(rnd=1, noReply=True)])
        self.assertFalse(c["ok"])
        self.assertIn("(no reply)", c["reasons"][0])
        self.assertFalse(self.check([entry(principles=None, noReply=True)])["ok"])

    def test_head_compares_lower_case(self):
        self.assertTrue(self.check([entry(head="H1", principles=full())], head="h1")["ok"])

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


class Stage2Rules(unittest.TestCase):
    def table(self, rows):
        return run([["checkTable", [rows, SECTIONS, PATHS]]])[0]

    def test_fail_row_with_bad_evidence_still_counts_as_a_fail_row(self):
        c = self.table([row(1), row(2), row(3, "fail", "/etc/hosts.ts:3", obligation="o", consequence="c")])
        self.assertIn(3, c["failRows"])
        self.assertIn(3, c["badEvidence"])
        self.assertEqual(c["reason"], "incomplete")

    def test_fail_row_with_no_cite_still_counts_as_a_fail_row(self):
        c = self.table([row(1), row(2), row(3, "fail", "looks wrong", obligation="o", consequence="c")])
        self.assertIn(3, c["failRows"])
        self.assertIn(3, c["badEvidence"])

    def test_a_fail_row_and_a_missing_row_are_both_named(self):
        c = self.table([row(1), row(3, "fail", "README.md:2", obligation="o", consequence="c")])
        self.assertEqual(c["failRows"], [3])
        self.assertEqual(c["missing"], [2])
        self.assertEqual(c["reason"], "incomplete")
        self.assertTrue(any("[BLOCKING] principle 3" in f for f in c["findings"]), c["findings"])
        self.assertTrue(any("missing rows for principles 2" in f for f in c["findings"]), c["findings"])

    def test_dot_prefixed_and_backtick_cites_are_accepted(self):
        got = run([
            ["citesOf", ["see `dot_t3/workflows/change.ts:42`"]],
            ["citesOf", [".chezmoiignore:10"]],
            ["citesOf", [".github/workflows/ci.yml:15"]],
        ])
        self.assertEqual(got[0]["files"], [{"path": "dot_t3/workflows/change.ts", "from": 42, "to": 42}])
        self.assertEqual(got[1]["files"], [{"path": ".chezmoiignore", "from": 10, "to": 10}])
        self.assertEqual(got[2]["files"], [{"path": ".github/workflows/ci.yml", "from": 15, "to": 15}])

    def test_absolute_and_parent_cites_in_backticks_are_still_bad(self):
        got = run([["citesOf", ["`/etc/hosts:3`"]], ["citesOf", ["`a/../b.ts:3`"]]])
        self.assertTrue(got[0]["bad"])
        self.assertTrue(got[1]["bad"])

    def test_a_bare_word_with_a_number_is_not_a_file(self):
        self.assertEqual(run([["citesOf", ["step:3 done"]]])[0]["files"], [])


class SharedPrinciplesSource(unittest.TestCase):
    """Intent item 2: change.ts and merge-gate.ts read design-principles.md and decide whether a PR changes it through one module (principles_source.ts): the same path, repo and changed-file predicate."""

    ROOT = Path(__file__).resolve().parents[2]

    def test_both_workflows_take_the_path_repo_and_predicate_from_the_shared_module_and_call_it(self):
        source = (self.ROOT / "dot_local/share/agent-harness/principles/principles_source.ts").read_text(encoding="utf-8")
        self.assertIn("export function changesPrinciplesFile", source)
        self.assertIn("export { PRINCIPLES_REPO, PRINCIPLES_PATH };", source)
        for name in ("dot_t3/workflows/change.ts", "dot_t3/workflows/merge-gate.ts"):
            text = (self.ROOT / name).read_text(encoding="utf-8")
            line = next(l for l in text.splitlines() if l.startswith("import") and "principles_source.ts" in l)
            for symbol in ("PRINCIPLES_PATH", "PRINCIPLES_REPO", "changesPrinciplesFile"):
                self.assertIn(symbol, line, name)
            self.assertIn("changesPrinciplesFile(", text.split(line, 1)[1], name)


if __name__ == "__main__":
    unittest.main()
