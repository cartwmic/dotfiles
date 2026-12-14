#!/usr/bin/env python3
"""Review acceptance (workflow_clients/review-acceptance.ts) and the private-reasons marker in ask-owner.ts.

The TypeScript runs through the loader the workflow tests use (ts_loader.js), in one node process per batch of calls. The mutation tests start from
fixtures/finding-triage-record.json (three reviewers: two pass, one fails with two findings, both declined) and from
fixtures/finding-triage-legacy.json (an old pass-only record).

    python3 -B tests/t3-workflows/test_review_acceptance.py -v
"""
from __future__ import annotations

import copy
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HARNESS = REPO / "dot_local/share/agent-harness"
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
ACCEPTANCE = HARNESS / "workflow_clients/review-acceptance.ts"
ASK_OWNER = HARNESS / "workflow_clients/ask-owner.ts"
FIXTURES = REPO / "tests/t3-workflows/fixtures"
MARKER = "\n--- private reasons (not for notices) ---\n"

# One node process: load the helpers through ts_loader.js, call each named function, and report each value or error.
RUNNER = r"""
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  const req = JSON.parse(inp);
  const { loadTs } = require(req.loader);
  const ra = loadTs(req.acceptance);
  const ao = loadTs(req.askOwner);
  const fns = {
    acceptReviews: ra.acceptReviews, resolveDispositions: ra.resolveDispositions, slugify: ra.slugify, findingRef: ra.findingRef,
    privateReasonsMarker: ao.privateReasonsMarker, stripPrivateReasons: ao.stripPrivateReasons, askNoticeText: ao.askNoticeText,
  };
  if (req.workflow) Object.assign(fns, loadTs(req.workflow));
  const out = req.ops.map(([name, args]) => {
    try { return { ok: true, value: fns[name](...args) }; } catch (e) { return { ok: false, error: String((e && e.message) || e) }; }
  });
  process.stdout.write(JSON.stringify(out));
});
"""


def run(ops, workflow=None):
    payload = {"loader": str(LOADER), "acceptance": str(ACCEPTANCE), "askOwner": str(ASK_OWNER), "workflow": workflow, "ops": ops}
    proc = subprocess.run(["node", "-e", RUNNER], input=json.dumps(payload), capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(f"node failed: {proc.stderr}")
    results = json.loads(proc.stdout)
    for r in results:
        if not r["ok"]:
            raise AssertionError(r["error"])
    return [r["value"] for r in results]


def accept(record):
    (v,) = run([["acceptReviews", [record]]])
    return v["ok"], v["reason"]


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class AcceptReviews(unittest.TestCase):
    def setUp(self):
        self.record = fixture("finding-triage-record.json")

    def assertAccepted(self, record):
        ok, reason = accept(record)
        self.assertTrue(ok, reason)
        return reason

    def assertRefused(self, record, because):
        ok, reason = accept(record)
        self.assertFalse(ok, f"accepted but should refuse ({because}): {reason}")
        self.assertIn(because, reason)

    def test_the_triaged_record_is_accepted(self):
        """A triaged record needs independent confirmation before acceptance."""
        self.assertRefused(self.record, "unconfirmed decline")

    def test_an_old_pass_only_record_is_accepted(self):
        """The old pass-only format cannot establish review coverage."""
        self.assertRefused(fixture("finding-triage-legacy.json"), "legacy pass-only record")

    def test_an_old_record_with_a_failed_vote_is_refused(self):
        rec = fixture("finding-triage-legacy.json")
        rec["reviews"][1]["verdict"] = "fail"
        self.assertRefused(rec, "did not pass: beta")

    def test_an_all_pass_record_with_history_is_accepted(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2] = {"name": "gamma", "verdict": "pass", "failed": False, "invalidDeferral": False, "findings": [], "findingCount": 0, "text": "VERDICT: pass"}
        del rec["triage"]
        rec["triageHistory"] = [{"round": 1, "result": "changed"}]
        self.assertAccepted(rec)

    def test_an_uppercase_head_is_accepted(self):
        rec = copy.deepcopy(self.record)
        rec["head"] = rec["head"].upper()
        rec["triage"]["head"] = rec["triage"]["head"].upper()
        head, tree, base = self.record["head"], "1" * 40, "2" * 40
        target = {"run": rec["name"], "workflow": "workflow-1", "head": head, "tree": tree, "base": base, "round": rec["reviewRound"]}
        judges = [
            {**target, "stage": "judge-" + name, "runId": "job-" + name, "threadId": "thread-" + name,
             "providerInstanceId": "provider-" + name, "executedModel": "model-" + name, "family": "family-" + name,
             "output_sha256": name * 64, "blind": True}
            for name in ("b", "c")
        ]
        evidence = {
            "target": target,
            "builder": {**target, "stage": "builder", "runId": "job-a", "threadId": "thread-a", "providerInstanceId": "provider-a",
                        "executedModel": "model-a", "family": "family-a", "output_sha256": "a" * 64, "blind": False},
            "judges": judges,
            "confirmations": [
                {**d, "judge": j["runId"], "confirms": True}
                for j in judges
                for d in rec["triage"]["dispositions"]
            ],
        }
        (v,) = run([["acceptReviews", [rec, evidence, "shared"]]])
        self.assertTrue(v["ok"], v["reason"])
        self.assertIn("2 declined", v["reason"])

    def test_a_missing_roster_with_a_failed_vote_removed_is_refused(self):
        rec = copy.deepcopy(self.record)
        del rec["expectedReviewers"]
        del rec["reviews"][2]
        self.assertRefused(rec, "expectedReviewers")

    def test_a_missing_vote_is_refused(self):
        rec = copy.deepcopy(self.record)
        del rec["reviews"][1]
        self.assertRefused(rec, "do not match the roster")

    def test_an_extra_vote_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"].append({"name": "delta", "verdict": "pass", "failed": False, "invalidDeferral": False, "findings": [], "findingCount": 0})
        self.assertRefused(rec, "do not match the roster")

    def test_a_reviewer_that_votes_twice_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"].append(copy.deepcopy(rec["reviews"][0]))
        self.assertRefused(rec, "appears twice")

    def test_a_blank_finding_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2]["findings"][1] = "   "
        self.assertRefused(rec, "a finding is blank")

    def test_a_finding_repeated_after_trimming_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2]["findings"][1] = rec["reviews"][2]["findings"][0] + "  "
        rec["reviews"][2]["findingCount"] = 2
        self.assertRefused(rec, "a finding repeats")

    def test_a_dropped_finding_with_its_answer_is_refused_by_the_kept_count(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2]["findings"].pop(1)
        rec["triage"]["dispositions"].pop(1)
        self.assertRefused(rec, "findingCount 2 does not match 1 findings")

    def test_a_finding_count_that_does_not_match_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2]["findingCount"] = 3
        self.assertRefused(rec, "findingCount 3 does not match 2 findings")

    def test_a_disposition_with_the_wrong_finding_text_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0]["finding"] = "a softer wording of the finding"
        self.assertRefused(rec, "does not match its original reviewer and finding")

    def test_a_disposition_with_the_wrong_reviewer_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0]["reviewer"] = "alpha"
        self.assertRefused(rec, "does not match its original reviewer and finding")

    def test_a_forged_ref_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][1]["ref"] = rec["triage"]["dispositions"][1]["ref"][:-1] + "9"
        self.assertRefused(rec, "is not a finding under review")

    def test_a_stale_round_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["round"] = 2
        self.assertRefused(rec, "triage is for round 2")

    def test_a_round_that_is_not_a_positive_integer_is_refused(self):
        for bad in (0, "1", 1.5):
            with self.subTest(reviewRound=bad):
                rec = copy.deepcopy(self.record)
                rec["reviewRound"] = bad
                self.assertRefused(rec, "reviewRound is not a positive integer")

    def test_a_head_that_is_not_40_hex_is_refused(self):
        for bad in ("abc", "3c1f0a9d2b7e4f6a8c5d0e1f2a3b4c5d6e7f8a9"):
            with self.subTest(head=bad):
                rec = copy.deepcopy(self.record)
                rec["head"] = bad
                self.assertRefused(rec, "head is not a full 40-hex commit")

    def test_a_triage_for_another_head_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["head"] = "0" * 40
        self.assertRefused(rec, "triage is for another head")

    def test_a_declined_answer_without_a_reason_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0]["reason"] = "  "
        self.assertRefused(rec, "declined needs a reason")

    def test_a_maintainability_decline_needs_a_design_principles_section(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0]["test"] = "maintainable"
        rec["triage"]["dispositions"][0]["section"] = ""
        self.assertRefused(rec, "design-principles section")

    def test_a_follow_up_needs_a_scope(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0].update({"outcome": "follow-up", "test": "in-intent", "scope": "", "reason": "old problem"})
        self.assertRefused(rec, "scope")

    def test_a_fixed_claim_does_not_clear(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0].update({"outcome": "fixed", "test": "", "check": "ran the lint job"})
        self.assertRefused(rec, "fixed, not a decline")

    def test_an_unresolved_answer_does_not_clear(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"][0].update({"outcome": "unresolved", "test": "", "reason": "the lock needs a real fix"})
        self.assertRefused(rec, "unresolved")

    def test_a_missing_answer_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"].pop(1)
        self.assertRefused(rec, "no answer")

    def test_a_repeated_answer_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triage"]["dispositions"].append(copy.deepcopy(rec["triage"]["dispositions"][0]))
        self.assertRefused(rec, "answered 2 times")

    def test_an_all_pass_record_with_dispositions_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2] = {"name": "gamma", "verdict": "pass", "failed": False, "invalidDeferral": False, "findings": [], "findingCount": 0}
        self.assertRefused(rec, "dispositions but no review failed")

    def test_a_failed_review_with_no_triage_is_refused(self):
        rec = copy.deepcopy(self.record)
        del rec["triage"]
        self.assertRefused(rec, "no triage")

    def test_a_wrong_schema_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["triageSchema"] = 2
        self.assertRefused(rec, "triageSchema is not 1")

    def test_a_run_without_a_name_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["name"] = ""
        self.assertRefused(rec, "no name")

    def test_a_blocked_reviewer_is_refused_even_on_pass(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][0]["failed"] = True
        self.assertRefused(rec, "failed must be false")

    def test_an_invalid_deferral_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][1]["invalidDeferral"] = True
        self.assertRefused(rec, "invalidDeferral must be false")

    def test_a_pass_vote_with_findings_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][0]["findings"] = ["something"]
        rec["reviews"][0]["findingCount"] = 1
        self.assertRefused(rec, "a pass carries findings")

    def test_a_fail_vote_with_no_findings_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][2]["findings"] = []
        rec["reviews"][2]["findingCount"] = 0
        self.assertRefused(rec, "a fail has no findings")

    def test_an_unknown_verdict_is_refused(self):
        rec = copy.deepcopy(self.record)
        rec["reviews"][0]["verdict"] = "maybe"
        self.assertRefused(rec, "verdict is")


class ResolveDispositions(unittest.TestCase):
    REFS = ["run:h:r1:a:1", "run:h:r1:a:2"]

    def resolve(self, replies, mode="repair"):
        (v,) = run([["resolveDispositions", [self.REFS, replies, mode]]])
        return v

    def answer(self, ref, outcome="declined", **kw):
        base = {"ref": ref, "outcome": outcome, "test": "real", "section": "", "scope": "", "reason": "evidence", "check": ""}
        if outcome == "follow-up":
            base.update({"test": "in-intent", "scope": "predates this change"})
        if outcome == "fixed":
            base.update({"test": "", "check": "ran it"})
        if outcome == "unresolved":
            base.update({"test": ""})
        base.update(kw)
        return base

    def test_reply_order_does_not_matter(self):
        out = self.resolve([self.answer(self.REFS[1]), self.answer(self.REFS[0])])
        self.assertTrue(out["clear"])
        self.assertEqual(out["counts"]["declined"], 2)

    def test_declines_and_follow_ups_clear(self):
        out = self.resolve([self.answer(self.REFS[0]), self.answer(self.REFS[1], "follow-up")])
        self.assertTrue(out["clear"])
        self.assertEqual(out["counts"]["followUp"], 1)

    def test_an_unresolved_answer_never_clears(self):
        out = self.resolve([self.answer(self.REFS[0]), self.answer(self.REFS[1], "unresolved")])
        self.assertFalse(out["clear"])
        self.assertEqual(out["unresolved"], [self.REFS[1]])

    def test_a_fixed_answer_never_clears(self):
        out = self.resolve([self.answer(self.REFS[0]), self.answer(self.REFS[1], "fixed")])
        self.assertFalse(out["clear"])
        self.assertEqual(out["counts"]["fixed"], 1)

    def test_assess_mode_refuses_fixed(self):
        out = self.resolve([self.answer(self.REFS[0]), self.answer(self.REFS[1], "fixed")], mode="assess")
        self.assertFalse(out["clear"])
        self.assertIn("fixed is not allowed in assess mode", [i["problem"] for i in out["invalid"]])

    def test_a_reference_not_under_review_is_invalid(self):
        out = self.resolve([self.answer(self.REFS[0]), self.answer(self.REFS[1]), self.answer("run:h:r1:a:9")])
        self.assertFalse(out["clear"])
        self.assertEqual(out["invalid"], [{"ref": "run:h:r1:a:9", "problem": "not a finding under review"}])

    def test_a_missing_reference_is_invalid(self):
        out = self.resolve([self.answer(self.REFS[0])])
        self.assertFalse(out["clear"])
        self.assertEqual(out["invalid"], [{"ref": self.REFS[1], "problem": "no answer"}])


class References(unittest.TestCase):
    def test_slugify_is_the_change_workflow_rule(self):
        (slug, long_slug, empty) = [v for v in run([["slugify", ["Agent 41: Finding triage!"]], ["slugify", ["x" * 60]], ["slugify", ["!!!"]]])]
        self.assertEqual(slug, "agent-41-finding-triage")
        self.assertEqual(long_slug, "x" * 40)
        self.assertEqual(empty, "run")

    def test_a_finding_ref_lowercases_the_head_and_counts_from_one(self):
        (ref,) = run([["findingRef", ["agent-41-example", "3C1F0A9D2B7E4F6A8C5D0E1F2A3B4C5D6E7F8A9B", 1, "gamma", 2]]])
        self.assertEqual(ref, "agent-41-example:3c1f0a9d2b7e4f6a8c5d0e1f2a3b4c5d6e7f8a9b:r1:gamma:2")


class PrivateReasons(unittest.TestCase):
    def test_the_marker_is_one_fixed_string(self):
        (marker,) = run([["privateReasonsMarker", []]])
        self.assertEqual(marker, MARKER)

    def test_text_without_the_marker_comes_back_whole(self):
        (v,) = run([["stripPrivateReasons", ["Merge shared PR (squash): Fix X?"]]])
        self.assertEqual(v, "Merge shared PR (squash): Fix X?")

    def test_text_with_the_marker_loses_the_marker_and_all_after_it(self):
        (v,) = run([["stripPrivateReasons", ["Headline" + MARKER + "PRIVATE reason"]]])
        self.assertEqual(v, "Headline")

    def test_a_second_marker_is_removed_too(self):
        (v,) = run([["stripPrivateReasons", ["a" + MARKER + "b" + MARKER + "c"]]])
        self.assertEqual(v, "a")

    def test_the_notice_strips_private_reasons_before_the_1500_character_cut(self):
        title = "a" * 1490 + MARKER + "PRIVATE-REASON"
        (notice,) = run([["askNoticeText", ["change", "run1", "approve-merge", {"title": title}]]])
        self.assertEqual(notice.split("\n")[1], "a" * 1490)
        self.assertNotIn("PRIVATE", notice)
        self.assertNotIn("private reasons", notice)

    def test_the_notice_keeps_a_title_without_the_marker_unchanged(self):
        title = "Merge shared PR (squash): Fix X?"
        (notice,) = run([["askNoticeText", ["change", "run1", "approve-merge", {"title": title}]]])
        self.assertEqual(notice.split("\n")[1], title)


class LoaderAndPurity(unittest.TestCase):
    def test_a_workflow_style_import_loads_the_helper(self):
        # Workflows import helpers as "../../.local/share/agent-harness/<folder>/<file>.ts"; ts_loader.js (and T3's loader) serve that path from the repo.
        src = (
            'import { acceptReviews, slugify } from "../../.local/share/agent-harness/workflow_clients/review-acceptance.ts";\n'
            "export function probe(r: any) {\n"
            "  const res = acceptReviews(r);\n"
            "  return { ok: res.ok, reason: res.reason, slug: slugify(r.name) };\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "change.ts"
            wf.write_text(src, encoding="utf-8")
            (v,) = run([["probe", [fixture("finding-triage-record.json")]]], workflow=str(wf))
        self.assertFalse(v["ok"])
        self.assertIn("unconfirmed decline", v["reason"])
        self.assertEqual(v["slug"], "agent-41-example")

    def test_the_helper_imports_nothing_and_exports_only_functions(self):
        # ts_loader.js and T3's loader rewrite only `export function`; an import or another export would not load there.
        text = ACCEPTANCE.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^import .*$", text, re.M), [], "review-acceptance.ts imports nothing")
        self.assertEqual(sorted(set(re.findall(r"^export (\w+)", text, re.M))), ["function"])


if __name__ == "__main__":
    unittest.main()
