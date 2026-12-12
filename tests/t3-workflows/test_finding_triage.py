#!/usr/bin/env python3
"""Finding triage in an ordinary diff review (writer side, main case).

Three-reviewer shape from the plan, on the two reviewers the stand-in runtime configures: one passes, one fails with two findings.
The builder answers both findings with a decline each and leaves the tree unchanged. The run must clear the reviewed commit with
no second diff review and no assessment, and the change record must hold both original votes and both reasons, and pass
acceptReviews (the record is written only when it does).

Uses the same stand-in T3 runtime as test_t3_workflows.py (run_harness) and CHANGE_COMMON from harness_lib.py.

    python3 -B tests/t3-workflows/test_finding_triage.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_lib import CHANGE_COMMON  # noqa: E402
from test_t3_workflows import run_harness  # noqa: E402

TRIAGE_MAIN_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': (n, o) => {
    // The refs are in the brief as `- <ref> (<reviewer>): <finding>` lines. Each one gets a decline and the tree is left alone.
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref, i) => ({ ref, outcome: 'declined', test: i === 0 ? 'useful' : 'real', section: '', scope: '', reason: `evidence for finding ${i + 1}`, check: '' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
const rec = recordOf(r.result);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  summary: r.result.summary,
  endRows: endRows(p.name),
  record: {
    triageSchema: rec.triageSchema,
    reviewRound: rec.reviewRound,
    expectedReviewers: rec.expectedReviewers,
    reviews: rec.reviews.map((v) => ({ name: v.name, verdict: v.verdict, failed: v.failed, invalidDeferral: v.invalidDeferral, findingCount: v.findingCount, findings: v.findings })),
    triage: rec.triage === undefined ? null : rec.triage,
  },
}));
});
"""


class FindingTriageTests(unittest.TestCase):
    def test_main_case_two_declines_clear_the_unchanged_commit_with_no_second_review(self):
        out = run_harness("finding-triage-main", TRIAGE_MAIN_JS)
        self.assertEqual(out["outcome"], "completed")
        calls = out["calls"]
        # one review round: no second diff review of the same commit, no assessment
        self.assertEqual(sorted(c for c in calls if c.startswith("diff-review")), ["diff-review-neon", "diff-review-opus"])
        self.assertEqual([c for c in calls if c.startswith("fix-")], ["fix-review-f1"])
        self.assertFalse(any("assess" in c for c in calls))
        self.assertIn("2 declined", out["summary"])
        rec = out["record"]
        self.assertEqual(rec["triageSchema"], 1)
        self.assertEqual(rec["reviewRound"], 1)
        self.assertEqual(sorted(rec["expectedReviewers"]), ["neon", "opus"])
        # all three original votes are kept: the failing one with its two findings, the passing one with none
        votes = {v["name"]: v for v in rec["reviews"]}
        self.assertEqual(votes["neon"]["verdict"], "fail")
        self.assertEqual(votes["neon"]["findingCount"], 2)
        self.assertEqual(len(votes["neon"]["findings"]), 2)
        self.assertEqual(votes["opus"]["verdict"], "pass")
        self.assertEqual(votes["opus"]["findingCount"], 0)
        for v in rec["reviews"]:
            self.assertFalse(v["failed"])
            self.assertFalse(v["invalidDeferral"])
        # the triage holds one disposition per finding, with the reviewer and finding copied from the review
        triage = rec["triage"]
        self.assertIsNotNone(triage)
        self.assertEqual(triage["round"], 1)
        dispositions = triage["dispositions"]
        self.assertEqual(len(dispositions), 2)
        self.assertEqual([d["outcome"] for d in dispositions], ["declined", "declined"])
        self.assertEqual([d["reviewer"] for d in dispositions], ["neon", "neon"])
        self.assertEqual([d["finding"] for d in dispositions], ["the duplicate check already runs in verify", "a case no caller reaches"])
        self.assertEqual(len({d["ref"] for d in dispositions}), 2)
        self.assertEqual([d["reason"] for d in dispositions], ["evidence for finding 1", "evidence for finding 2"])
        self.assertEqual(out["endRows"], ["completed"])


if __name__ == "__main__":
    unittest.main()
