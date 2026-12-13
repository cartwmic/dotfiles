"""An incomplete review round stops its own stage: a reviewer with no usable reply must not lead to a revise, a fix, an owner question, a record or a publication.

Each incomplete case makes one reviewer's turn unusable (the turn fails, so it has no structured reply) and nothing else, and the failure persists across
the stage's re-runs. On the base commit, which had no such stop, four of these cases failed and the adopt case passed as a guard.

The contradictory-reply cases are replies the schema allows but the declared contract does not: a pass that lists findings, a fail that lists none, a check-in
gaps verdict with no gap row. They are unusable, so their stage ends at once. The revised-plan case makes the revise round's reviewer unusable. The genuine-negative
cases are usable fails and gaps, and still go to their repair.

Every negative case also asserts that its stage's own reviewer was called. A run that stops before that stage has no calls, asks or record either, so the
absence checks alone would pass it. The positive controls at the end cover a complete round, which must still complete with no revise, fix or question, and a
genuine negative vote, which must still go to its ordinary repair.
"""
from __future__ import annotations

import json
import unittest

from harness_lib import CHANGE_COMMON  # noqa: E402
from test_t3_workflows import run_harness  # noqa: E402
from test_t3_workflows import ADOPT_FIXTURE  # noqa: E402

SUMMARY_JS = r"""
const summary = (p, r) => ({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  asks: asks.map((a) => a.name),
  endRows: endRows(p.name),
  recordWritten: fs.existsSync(recordFileFor(p.name)),
});
const TURN_FAILED = 'the reviewer turn failed (no structured reply)';
"""

# An adopt run's summary also reads its own log rows: its adopt rows, the reviewers that failed, and the deferral checks.
ADOPT_SUMMARY_JS = SUMMARY_JS + r"""
const adoptSummary = (x) => {
  const rows = logRows().filter((row) => row.run === x.p.name);
  return {
    ...summary(x.p, x.r),
    adoptRows: x.rows.map((row) => row.outcome),
    reviewerFailedAgents: rows.filter((row) => row.stage === 'reviewer-failed').map((row) => row.agent),
    deferralRows: rows.filter((row) => row.stage === 'review-deferrals').map((row) => ({ reviewer: row.reviewer, outcome: row.outcome })),
  };
};
"""

# Plan: plan-check-neon never replies. Base revises the plan and asks the owner; the stage must end plan-failed at once.
PLAN_JS = CHANGE_COMMON + SUMMARY_JS + r"""
runScenario(async () => {
reset();
script.fails = (n) => (n.startsWith('plan-check-neon') ? TURN_FAILED : null);
script.answer = () => 'abort';
const p = changePayload(repo, { ownerIntent: 'ROSTER-INTENT' });
const r = await done(p);
console.log(JSON.stringify(summary(p, r)));
});
"""

# Check-in: checkin-c1-neon never replies. Base sends the builder to fix gaps and asks the owner; the stage must end checkin-failed at once.
CHECKIN_JS = CHANGE_COMMON + SUMMARY_JS + r"""
runScenario(async () => {
reset();
script.fails = (n) => (n.startsWith('checkin-c') && n.endsWith('-neon') ? TURN_FAILED : null);
script.answer = () => 'abort';
const p = changePayload(repo, { ownerIntent: 'ROSTER-INTENT' });
const r = await done(p);
console.log(JSON.stringify(summary(p, r)));
});
"""

# Diff, full run: diff-review-neon never replies. Base sends the builder to fix the review; the stage must end review-failed at once.
DIFF_JS = CHANGE_COMMON + SUMMARY_JS + r"""
runScenario(async () => {
reset();
script.fails = (n) => (n.startsWith('diff-review-neon') ? TURN_FAILED : null);
script.answer = () => 'abort';
const p = changePayload(repo, { ownerIntent: 'ROSTER-INTENT' });
const r = await done(p);
console.log(JSON.stringify(summary(p, r)));
});
"""

# Diff, adopt run: diff-review-neon never replies on the adopted branch. The run must end review-failed with no question and no record.
ADOPT_DIFF_JS = ADOPT_FIXTURE + SUMMARY_JS + r"""
runScenario(async () => {
reset();
script.fails = (n) => (n.startsWith('diff-review-neon') ? TURN_FAILED : null);
script.answer = () => 'abort';
const x = await adoptRun({ adoptBranch: 'feat' });
console.log(JSON.stringify({ ...summary(x.p, x.r), adoptRows: x.rows.map((row) => row.outcome) }));
});
"""

# Closeout: closeout-review-neon never replies on a vouched closeout. The run must end closeout-failed with no owner question and no record.
CLOSEOUT_JS = CHANGE_COMMON + SUMMARY_JS + r"""
runScenario(async () => {
reset();
const closeout = path.join(tmpRoot, 'roster-closeout.md');
fs.writeFileSync(closeout, 'Closeout text for the roster round.\n');
script.fails = (n) => (n.startsWith('closeout-review-neon') ? TURN_FAILED : null);
script.answer = () => 'abort';
const p = changePayload(repo, { closeoutFile: closeout });
const r = await done(p);
console.log(JSON.stringify(summary(p, r)));
});
"""


class AnIncompleteRoundEndsItsStage(unittest.TestCase):
    # Every assertion message carries the whole run summary (outcome, calls, asks, end rows, record), so a failure shows the whole run.
    def test_a_plan_reviewer_with_no_reply_ends_plan_failed_with_no_revise_and_no_question(self):
        out = run_harness("roster-plan-no-reply", PLAN_JS)
        ctx = json.dumps(out)
        self.assertEqual(out["outcome"], "plan-failed", ctx)
        self.assertIn("plan-check-neon", out["calls"], ctx)
        self.assertEqual([c for c in out["calls"] if c.startswith("revise-")], [], ctx)
        self.assertEqual(out["asks"], [], ctx)
        self.assertFalse(out["recordWritten"], ctx)

    def test_a_check_in_reviewer_with_no_reply_ends_checkin_failed_with_no_fix_and_no_question(self):
        out = run_harness("roster-checkin-no-reply", CHECKIN_JS)
        ctx = json.dumps(out)
        self.assertEqual(out["outcome"], "checkin-failed", ctx)
        self.assertIn("checkin-c1-neon", out["calls"], ctx)
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], [], ctx)
        self.assertEqual([c for c in out["calls"] if c.startswith("diff-review-")], [], ctx)
        self.assertEqual(out["asks"], [], ctx)
        self.assertFalse(out["recordWritten"], ctx)

    def test_a_full_diff_reviewer_with_no_reply_ends_review_failed_with_no_fix_and_no_question(self):
        out = run_harness("roster-diff-no-reply", DIFF_JS)
        ctx = json.dumps(out)
        self.assertEqual(out["outcome"], "review-failed", ctx)
        self.assertIn("diff-review-neon", out["calls"], ctx)
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], [], ctx)
        self.assertEqual(out["asks"], [], ctx)
        self.assertFalse(out["recordWritten"], ctx)

    def test_an_adopt_diff_reviewer_with_no_reply_ends_review_failed_with_no_question_and_no_record(self):
        out = run_harness("roster-adopt-diff-no-reply", ADOPT_DIFF_JS)
        ctx = json.dumps(out)
        self.assertEqual(out["outcome"], "review-failed", ctx)
        self.assertIn("diff-review-neon", out["calls"], ctx)
        self.assertEqual(out["asks"], [], ctx)
        self.assertFalse(out["recordWritten"], ctx)

    def test_a_closeout_reviewer_with_no_reply_ends_closeout_failed_with_no_question_and_no_record(self):
        out = run_harness("roster-closeout-no-reply", CLOSEOUT_JS)
        ctx = json.dumps(out)
        self.assertEqual(out["outcome"], "closeout-failed", ctx)
        self.assertIn("closeout-review-neon", out["calls"], ctx)
        self.assertEqual(out["asks"], [], ctx)
        self.assertFalse(out["recordWritten"], ctx)


# Positive control: every reviewer of every stage replies with a usable verdict and all pass. The run completes as before: no revise, no fix, no question.
# The closeout publish needs a stand-in publisher that gives each artifact its own id, as the existing scenarios do.
COMPLETE_ROUND_JS = CHANGE_COMMON + SUMMARY_JS + r"""
runScenario(async () => {
reset();
const pubCounter = path.join(tmpRoot, 'roster-publish-counter');
fs.writeFileSync(pubCounter, '0');
process.env.CHANGE_SHARTIFACT_BIN = fakeBin('roster-publish', `c=$(cat '${pubCounter}'); c=$((c+1)); echo $c > '${pubCounter}'; echo "rev$c"; echo "https://shartifacts.example.com/view/rev$c"`);
const closeout = path.join(tmpRoot, 'roster-closeout-complete.md');
fs.writeFileSync(closeout, 'Closeout text for a complete round.\n');
script.answer = () => 'abort';
const p = changePayload(repo, { ownerIntent: 'ROSTER-INTENT', closeoutFile: closeout });
const r = await done(p);
console.log(JSON.stringify(summary(p, r)));
});
"""

# Positive control: a genuine negative vote (a usable fail with a finding) still goes to the ordinary repair, not to the incomplete-round stop.
GENUINE_FAIL_JS = CHANGE_COMMON + SUMMARY_JS + r"""
runScenario(async () => {
reset();
scripted({ 'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check is wrong'], notes: '', deferrals: [] } });
script.answer = () => 'abort';
const p = changePayload(repo, { ownerIntent: 'ROSTER-INTENT' });
const r = await done(p);
console.log(JSON.stringify(summary(p, r)));
});
"""


# Contradictory replies (allowed by the reply schema, not by the declared contract), a revised plan with an unusable revise-round reply, and usable negatives.
# One scenario runs every case in turn; each case is a setup and a start. A reply that is unusable must end its stage; a usable negative must go to its repair.
CONTRADICTORY_JS = CHANGE_COMMON + SUMMARY_JS + r"""
const intentPayload = () => changePayload(repo, { ownerIntent: 'ROSTER-INTENT' });
const closeoutPayload = () => {
  const closeout = path.join(tmpRoot, 'roster-contradictory-closeout.md');
  fs.writeFileSync(closeout, 'Closeout text for a contradictory reply.\n');
  return changePayload(repo, { closeoutFile: closeout });
};
const CASES = {
  'plan pass with findings': [() => scripted({ 'plan-check-neon': { verdict: 'pass', findings: 'the plan misses the rollback', deferrals: [] } }), intentPayload],
  'plan fail with no finding': [() => scripted({ 'plan-check-neon': { verdict: 'fail', findings: '', deferrals: [] } }), intentPayload],
  'closeout pass with findings': [() => scripted({ 'closeout-review-neon': { verdict: 'pass', findings: 'the closeout says more than the diff did', deferrals: [] } }), closeoutPayload],
  'closeout fail with no finding': [() => scripted({ 'closeout-review-neon': { verdict: 'fail', findings: '', deferrals: [] } }), closeoutPayload],
  'check-in gaps with only done rows': [() => scripted({ implement: writes('a.txt'), 'checkin-c1-neon': 'VERDICT: GAPS\nASK 1 | explicit | done | src/a.ts:1' }), intentPayload],
  'check-in pass with a dropped row': [() => scripted({ implement: writes('a.txt'), 'checkin-c1-neon': 'VERDICT: PASS\nASK 1 | explicit | dropped | src/a.ts:1' }), intentPayload],
  'revised plan with no reply': [() => {
    scripted({ 'plan-check-neon': 'VERDICT: FAIL\nneeds more', 'revise-plan-r1': validPlan('PLAN-V2') });
    script.fails = (n) => (n.startsWith('plan-check-neon-r1') ? TURN_FAILED : null);
  }, intentPayload],
  'plan pass with a deferral': [() => scripted({ 'plan-check-neon': { verdict: 'pass', findings: '', deferrals: [{ key: 'WORK-500', text: 'the retry can wait' }] } }), intentPayload],
  'closeout pass with a deferral': [() => scripted({ 'closeout-review-neon': { verdict: 'pass', findings: '', deferrals: [{ key: 'WORK-500', text: 'later' }] } }), closeoutPayload],
  'plan fail with a finding': [() => scripted({ 'plan-check-neon': 'VERDICT: FAIL\nneeds more' }), intentPayload],
  'check-in gap row': [() => scripted({ implement: writes('a.txt'), 'checkin-c1-neon': 'VERDICT: GAPS\nASK 1 | explicit | dropped | src/a.ts:1', 'fix-gaps-f1': writes('gap.txt') }), intentPayload],
};
runScenario(async () => {
  const out = {};
  for (const [label, [setup, start]] of Object.entries(CASES)) {
    reset();
    setup();
    script.answer = () => 'abort';
    const p = start();
    const r = await done(p);
    out[label] = summary(p, r);
  }
  console.log(JSON.stringify(out));
});
"""


# Each adopt case is its own scenario. adoptRun drops the feature worktree after each run, so a case that ran after another would find no worktree
# and stop at adopt-failed before any reviewer was called.
def adopt_case_js(setup: str) -> str:
    return ADOPT_FIXTURE + ADOPT_SUMMARY_JS + r"""
runScenario(async () => {
reset();
""" + setup + r"""
script.answer = () => 'abort';
const x = await adoptRun({ adoptBranch: 'feat' });
console.log(JSON.stringify(adoptSummary(x)));
});
"""


# The adopt stage: a pass that lists findings, and a fail that lists none, are unusable replies, so the run ends review-failed with no question and no record.
ADOPT_PASS_FINDINGS_JS = adopt_case_js(
    "scripted({ 'diff-review-neon': { verdict: 'pass', findings: 'the adopted branch breaks the tests', deferrals: [] } });")
ADOPT_FAIL_NO_FINDING_JS = adopt_case_js(
    "scripted({ 'diff-review-neon': { verdict: 'fail', findings: '', deferrals: [] } });")
# The adopt diff review permits deferrals. The deferral's key must be an open Plane item, or the deferral check refuses it and the reviewer fails for that reason.
ADOPT_PASS_DEFERRAL_JS = adopt_case_js(
    "setPlaneItem('WORK-500', {});\n"
    "scripted({ 'diff-review-neon': { verdict: 'pass', findings: '', deferrals: [{ key: 'WORK-500', text: 'the retry can wait' }] } });")

_RESULTS: dict[str, dict] = {}


def results(scenario: str, js: str) -> dict:
    # Each scenario is one harness process: its cases share one run and one result.
    if scenario not in _RESULTS:
        _RESULTS[scenario] = run_harness(scenario, js)
    return _RESULTS[scenario]


class AContradictoryReplyIsNotAVerdict(unittest.TestCase):
    # A case is checked on its outcome, on its stage's own reviewer having been called, and on no question, no record and no later call.
    def check(self, label, outcome, reached, no_prefix=()):
        case = results("roster-contradictory", CONTRADICTORY_JS)[label]
        ctx = json.dumps(case)
        self.assertEqual(case["outcome"], outcome, ctx)
        self.assertIn(reached, case["calls"], ctx)
        self.assertEqual(case["asks"], [], ctx)
        self.assertFalse(case["recordWritten"], ctx)
        for prefix in no_prefix:
            self.assertEqual([c for c in case["calls"] if c.startswith(prefix)], [], ctx)

    def test_a_plan_pass_that_lists_findings_ends_plan_failed_with_no_revise(self):
        self.check("plan pass with findings", "plan-failed", "plan-check-neon", no_prefix=("revise-",))

    def test_a_plan_fail_that_lists_no_finding_ends_plan_failed_with_no_revise(self):
        self.check("plan fail with no finding", "plan-failed", "plan-check-neon", no_prefix=("revise-",))

    def test_a_plan_pass_that_lists_a_deferral_ends_plan_failed_with_no_revise(self):
        self.check("plan pass with a deferral", "plan-failed", "plan-check-neon", no_prefix=("revise-",))

    def test_a_closeout_pass_that_lists_a_deferral_ends_closeout_failed(self):
        self.check("closeout pass with a deferral", "closeout-failed", "closeout-review-neon")

    def test_a_closeout_pass_that_lists_findings_ends_closeout_failed(self):
        self.check("closeout pass with findings", "closeout-failed", "closeout-review-neon")

    def test_a_closeout_fail_that_lists_no_finding_ends_closeout_failed(self):
        self.check("closeout fail with no finding", "closeout-failed", "closeout-review-neon")

    def test_a_check_in_gaps_verdict_with_only_done_rows_ends_checkin_failed_with_no_fix(self):
        self.check("check-in gaps with only done rows", "checkin-failed", "checkin-c1-neon", no_prefix=("fix-",))

    def test_a_check_in_pass_that_lists_a_gap_row_ends_checkin_failed_with_no_fix(self):
        self.check("check-in pass with a dropped row", "checkin-failed", "checkin-c1-neon", no_prefix=("fix-",))

    def test_a_revised_plan_round_with_no_reply_ends_plan_failed_with_no_second_revision(self):
        case = results("roster-contradictory", CONTRADICTORY_JS)["revised plan with no reply"]
        ctx = json.dumps(case)
        self.assertEqual(case["outcome"], "plan-failed", ctx)
        self.assertIn("revise-plan-r1", case["calls"], ctx)
        self.assertIn("plan-check-neon-r1", case["calls"], ctx)
        self.assertEqual([c for c in case["calls"] if c.startswith("revise-plan-r2")], [], ctx)
        self.assertEqual(case["asks"], [], ctx)
        self.assertFalse(case["recordWritten"], ctx)

    def test_an_adopt_pass_that_lists_findings_ends_review_failed_with_no_question(self):
        case = results("roster-adopt-pass-findings", ADOPT_PASS_FINDINGS_JS)
        ctx = json.dumps(case)
        self.assertEqual(case["outcome"], "review-failed", ctx)
        self.assertIn("diff-review-neon", case["calls"], ctx)
        self.assertEqual(case["asks"], [], ctx)
        self.assertFalse(case["recordWritten"], ctx)

    def test_an_adopt_fail_that_lists_no_finding_ends_review_failed_with_no_question(self):
        case = results("roster-adopt-fail-no-finding", ADOPT_FAIL_NO_FINDING_JS)
        ctx = json.dumps(case)
        self.assertEqual(case["outcome"], "review-failed", ctx)
        self.assertIn("diff-review-neon", case["calls"], ctx)
        self.assertEqual(case["asks"], [], ctx)
        self.assertFalse(case["recordWritten"], ctx)

    def test_an_adopt_pass_that_lists_a_deferral_is_still_permitted_and_checked(self):
        # The adopt diff review permits deferrals: its reply is usable, so it is not a failed reviewer and its deferral is accepted by the deferral check.
        case = results("roster-adopt-pass-deferral", ADOPT_PASS_DEFERRAL_JS)
        ctx = json.dumps(case)
        self.assertIn("diff-review-neon", case["calls"], ctx)
        self.assertNotIn("diff-review-neon", case["reviewerFailedAgents"], ctx)
        self.assertIn("neon", [row["reviewer"] for row in case["deferralRows"]], ctx)
        self.assertIn("ok", [row["outcome"] for row in case["deferralRows"]], ctx)


class AGenuineNegativeKeepsItsRepair(unittest.TestCase):
    def test_a_plan_fail_with_a_finding_still_goes_to_a_revise(self):
        case = results("roster-contradictory", CONTRADICTORY_JS)["plan fail with a finding"]
        ctx = json.dumps(case)
        self.assertIn("revise-plan-r1", case["calls"], ctx)
        self.assertNotEqual(case["outcome"], "plan-failed", ctx)

    def test_a_check_in_gap_row_still_goes_to_a_fix(self):
        case = results("roster-contradictory", CONTRADICTORY_JS)["check-in gap row"]
        ctx = json.dumps(case)
        self.assertIn("fix-gaps-f1", case["calls"], ctx)
        self.assertNotEqual(case["outcome"], "checkin-failed", ctx)


class AFullRoundKeepsItsDecisions(unittest.TestCase):
    def test_a_complete_round_of_passing_reviewers_completes_with_no_revise_fix_or_question(self):
        out = run_harness("roster-complete-round", COMPLETE_ROUND_JS)
        ctx = json.dumps(out)
        self.assertEqual(out["outcome"], "completed", ctx)
        self.assertEqual([c for c in out["calls"] if c.startswith(("revise-", "fix-"))], [], ctx)
        self.assertEqual(out["asks"], [], ctx)
        self.assertTrue(out["recordWritten"], ctx)

    def test_a_genuine_negative_vote_still_goes_to_the_ordinary_repair(self):
        out = run_harness("roster-genuine-fail", GENUINE_FAIL_JS)
        ctx = json.dumps(out)
        self.assertIn("fix-review-f1", out["calls"], ctx)


if __name__ == "__main__":
    unittest.main()
