#!/usr/bin/env python3
"""Diff-review and repair paths that do not depend on builder self-clearing.

The builder no longer answers review findings or clears them; the cases that tested that path are removed. What remains: the
reviewer brief, the deferral and verify checks, the repair baseline, the all-pass text, the review round count, the final tree check
and the adopt refusal.

Uses the same stand-in T3 runtime as test_t3_workflows.py (run_harness) and CHANGE_COMMON from harness_lib.py.

    python3 -B tests/t3-workflows/test_finding_triage.py -v
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_lib import CHANGE_COMMON  # noqa: E402
from test_t3_workflows import run_harness  # noqa: E402
from test_t3_workflows import ADOPT_FIXTURE  # noqa: E402

TRIAGE_MAIN_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const briefs = {};
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': (n, o) => { briefs.neon = o.brief; return { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] }; },
  'fix-review-f1': (n, o) => {
    briefs.fix = o.brief;
    // The refs are in the brief as `- <ref> (<reviewer>): <finding>` lines. Each one gets a decline and the tree is left alone.
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref, i) => ({ ref, outcome: 'declined', test: i === 0 ? 'useful' : 'real', section: '', scope: '', reason: `evidence for finding ${i + 1}`, check: '' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
const rec = r.result.outcome === 'completed' ? recordOf(r.result) : { head: '', triage: null, reviews: [] };
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  summary: r.result.summary,
  neonBrief: briefs.neon,
  fixBrief: briefs.fix,
  endRows: endRows(p.name),
  recordHead: rec.head,
  recordRefs: rec.triage ? rec.triage.dispositions.map((d) => d.ref) : [],
  decisionRows: logRows().filter((x) => x.run === p.name && (x.stage === 'triage-decision' || x.stage === 'review-triage')).map((x) => ({ stage: x.stage, outcome: x.outcome, phase: x.phase, attempt: x.attempt, review_round: x.review_round, head: x.head, ref: x.ref ?? null, outstanding: x.outstanding ?? null })),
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

# A failed review with a finding and a deferral that cannot be read: the deferral check comes first, so no builder repair runs.
TRIAGE_PLANE_DOWN_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': () => { setPlaneMode('down'); return { verdict: 'fail', findings: ['the duplicate check already runs in verify'], notes: '', deferrals: [{ key: 'WORK-9', text: 'a later change' }] }; },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
setPlaneMode('ok');
console.log(JSON.stringify({ outcome: r.result.outcome, calls: r.calls.map((c) => c.name), endRows: endRows(p.name) }));
});
"""


# The verify command leaves an untracked cache each run. A repair that fixes one finding must commit only the builder's file.
TRIAGE_CACHE_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'diff-review-neon-f1': { verdict: 'pass', findings: [], notes: '', deferrals: [] },
  'diff-review-opus-f1': { verdict: 'pass', findings: [], notes: '', deferrals: [] },
  'fix-review-f1': (n, o, ctx) => {
    writes('b.txt', 'x\n', false)(n, o, ctx);
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref, i) => (i === 0
      ? { ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'b.txt is written' }
      : { ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'evidence', check: '' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT', verifyCommand: 'echo cache > .verify-cache.txt' });
const r = await done(p);
const rec = r.result.outcome === 'completed' ? recordOf(r.result) : null;
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  files: rec ? gitIn(repo, 'show', '--name-only', '--format=', rec.head).trim().split('\n').filter(Boolean) : [],
}));
});
"""

# The builder removes only the verify cache (a file that was already in the baseline). Nothing real changed: review-failed, no second review.
TRIAGE_BASELINE_ONLY_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': (n, o, ctx) => {
    fs.unlinkSync(path.join(ctx.worktreePath, '.verify-cache.txt'));
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref) => ({ ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'evidence', check: '' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT', verifyCommand: 'echo cache > .verify-cache.txt' });
const r = await done(p);
console.log(JSON.stringify({ outcome: r.result.outcome, calls: r.calls.map((c) => c.name), endRows: endRows(p.name) }));
});
"""


# verify leaves a tracked file dirty: the tree-baseline step stops the run before any review.
TRIAGE_VERIFY_DIRTY_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT', verifyCommand: 'echo dirty >> a.txt' });
const r = await done(p);
console.log(JSON.stringify({ outcome: r.result.outcome, calls: r.calls.map((c) => c.name), endRows: endRows(p.name) }));
});
"""


class FindingTriageTests(unittest.TestCase):
    def test_ordinary_diff_reviewers_are_asked_for_findings_as_an_array_with_notes_apart(self):
        out = run_harness("finding-triage-brief", TRIAGE_MAIN_JS)
        brief = out["neonBrief"]
        self.assertIn("an array with one string per blocking finding", brief)
        self.assertIn("`notes` (anything else the builder should know", brief)

    def test_an_unreadable_deferral_with_a_finding_ends_plane_failed_and_no_builder_repairs(self):
        out = run_harness("finding-triage-plane-down", TRIAGE_PLANE_DOWN_JS)
        self.assertEqual(out["outcome"], "plane-failed")
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], [])

    def test_a_verify_cache_left_in_the_tree_never_enters_the_repair_commit(self):
        out = run_harness("finding-triage-cache", TRIAGE_CACHE_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertEqual(out["files"], ["b.txt"])

    def test_a_repair_that_only_removes_a_baseline_file_ends_review_failed_with_no_second_review(self):
        out = run_harness("finding-triage-baseline-only", TRIAGE_BASELINE_ONLY_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        self.assertFalse(any(c.startswith("diff-review") and c.endswith("-f1") for c in out["calls"]))

    def test_a_tracked_change_left_by_verify_ends_verify_failed_before_any_review(self):
        out = run_harness("finding-triage-verify-dirty", TRIAGE_VERIFY_DIRTY_JS)
        # finish() writes no end row on this path, so the outcome and the absence of any review are the proof
        self.assertEqual(out["outcome"], "verify-failed")
        self.assertFalse(any(c.startswith("diff-review") for c in out["calls"]))


# An ordinary pass prints the same summary and Plane texts as before finding triage. The vote is the only thing that varies:
# with notes, the notes stay on their own line, without a "Notes:" prefix.
ALL_PASS_JS = CHANGE_COMMON + r"""
const vote = __VOTE__;
runScenario(async () => {
  scripted({ implement: writes('a.txt'), 'diff-review-neon': vote });
  const p = changePayload(repo, { name: 'baseline-proof', ownerIntent: 'Compare ordinary passes' });
  const r = await done(p);
  same(r.result.outcome, 'completed', 'expected pass');
  const rec = recordOf(r.result);
  const clean = (s) => s.replaceAll(r.result.worktreePath, '<tree>').replaceAll(recordFileFor(p.name), '<record>').replaceAll(rec.head.slice(0, 12), '<head>');
  console.log(JSON.stringify({ summary: clean(r.result.summary), comments: planeTexts(p.planeItem).map(clean) }));
});
"""

# The base commit 56dfa7f8d, captured by running this same scenario on it. Only the generated run id differs between runs.
BASE_ALL_PASS = {
    "plain": {
        "summary": "Worktree: <tree> (change/baseline-proof) | Impl: built a.txt | opus: VERDICT: PASS | neon: VERDICT: PASS | Change record: <record>",
        "comments": [
            "[plane-lifecycle] run=baseline-proof id=baseline-proof-<id> event=started\nRun baseline-proof-<id> started.",
            "Run baseline-proof-<id>: intent review published",
            "Run baseline-proof-<id>: intent approved, building on branch change/baseline-proof",
            "Run baseline-proof-<id>: diff review round 1: opus PASS, neon PASS",
            "Run baseline-proof-<id>: completed: all reviewers passed on branch change/baseline-proof at <head>; change record <record>. The item stays In Progress until merge-gate merges the PR.",
            "[plane-lifecycle] run=baseline-proof id=baseline-proof-<id> event=ended outcome=completed\nRun baseline-proof-<id> ended: completed.",
        ],
    },
    "notes": {
        "summary": "Worktree: <tree> (change/baseline-proof) | Impl: built a.txt | opus: VERDICT: PASS | neon: VERDICT: PASS\ncheck this separately | Change record: <record>",
        "comments": [
            "[plane-lifecycle] run=baseline-proof id=baseline-proof-<id> event=started\nRun baseline-proof-<id> started.",
            "Run baseline-proof-<id>: intent review published",
            "Run baseline-proof-<id>: intent approved, building on branch change/baseline-proof",
            "Run baseline-proof-<id>: diff review round 1: opus PASS, neon PASS",
            "Run baseline-proof-<id>: completed: all reviewers passed on branch change/baseline-proof at <head>; change record <record>. The item stays In Progress until merge-gate merges the PR.",
            "[plane-lifecycle] run=baseline-proof id=baseline-proof-<id> event=ended outcome=completed\nRun baseline-proof-<id> ended: completed.",
        ],
    },
}


def _normal_run_id(text: str) -> str:
    return re.sub(r"baseline-proof-[0-9a-f]{8}", "baseline-proof-<id>", text)


class AllPassIsByteIdenticalToTheBase(unittest.TestCase):
    """An all-pass run prints exactly what the base printed: the summary and every Plane comment, with and without reviewer notes."""

    def _run(self, label, vote):
        out = run_harness(label, ALL_PASS_JS.replace("__VOTE__", json.dumps(vote)))
        return {"summary": _normal_run_id(out["summary"]), "comments": [_normal_run_id(c) for c in out["comments"]]}

    def test_a_plain_pass_prints_the_base_summary_and_plane_comments(self):
        got = self._run("all-pass-plain", {"verdict": "pass", "deferrals": [], "findings": [], "notes": ""})
        self.assertEqual(got, BASE_ALL_PASS["plain"])

    def test_a_pass_with_notes_prints_the_base_summary_with_the_notes_on_their_own_line(self):
        got = self._run("all-pass-notes", {"verdict": "pass", "deferrals": [], "findings": [], "notes": "check this separately"})
        self.assertEqual(got, BASE_ALL_PASS["notes"])


# The number a Plane progress line gives a diff review: the actual review, counted from one, whatever the fixes and gap repairs before it.
DIFF_ROUND_RE = re.compile(r"diff review round (\d+): ")


def _review_rounds(comments):
    return [m.group(1) for c in comments for m in [DIFF_ROUND_RE.search(c)] if m]


FAIL_THEN_PASS_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const FAIL = { verdict: 'fail', findings: ['the duplicate check already runs in verify'], notes: '', deferrals: [] };
const PASS = { verdict: 'pass', findings: [], notes: '', deferrals: [] };
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': FAIL,
  'diff-review-neon-f1': PASS,
  'diff-review-opus-f1': PASS,
  'fix-review-f1': (n, o, ctx) => {
    writes('b.txt')(n, o, ctx);
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref) => ({ ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'b.txt is written' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({ outcome: r.result.outcome, comments: planeTexts(p.planeItem) }));
});
"""

# The check-in finds a gap and a repair fixes it before any diff review. The first review is still review round 1.
GAP_FIRST_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1',
  'fix-gaps-f1': writes('b.txt'),
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({ outcome: r.result.outcome, calls: r.calls.map((c) => c.name), comments: planeTexts(p.planeItem) }));
});
"""


class PlaneReviewRoundCountsActualReviews(unittest.TestCase):
    def test_an_ordinary_pass_is_review_round_one(self):
        out = run_harness("round-pass", ALL_PASS_JS.replace("__VOTE__", json.dumps({"verdict": "pass", "deferrals": [], "findings": [], "notes": ""})))
        self.assertEqual(_review_rounds(out["comments"]), ["1"])

    def test_a_failed_review_then_a_pass_after_a_fix_is_round_one_then_round_two(self):
        out = run_harness("round-fail-then-pass", FAIL_THEN_PASS_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertEqual(_review_rounds(out["comments"]), ["1", "2"])

    def test_a_gap_repair_before_the_first_review_leaves_that_review_at_round_one(self):
        out = run_harness("round-gap-first", GAP_FIRST_JS)
        self.assertIn("fix-gaps-f1", out["calls"])
        self.assertEqual(_review_rounds(out["comments"]), ["1"])


# A reviewer's notes reach the change record beside its vote, on an ordinary run that passes.
NOTES_RECORD_JS = CHANGE_COMMON + r"""
runScenario(async () => {
  scripted({ implement: writes('a.txt'), 'diff-review-neon': { verdict: 'pass', findings: [], notes: 'check this separately', deferrals: [] } });
  const p = changePayload(repo, { name: 'notes-record', ownerIntent: 'Keep the reviewers notes in the record' });
  const r = await done(p);
  const rec = recordOf(r.result);
  console.log(JSON.stringify({ outcome: r.result.outcome, notes: rec.reviews.map((x) => [x.name, x.notes]) }));
});
"""


class ReviewRecordKeepsEachReviewersNotes(unittest.TestCase):
    def test_the_change_record_keeps_a_reviewers_notes_beside_its_vote(self):
        out = run_harness("record-keeps-notes", NOTES_RECORD_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertIn(["neon", "check this separately"], out["notes"])


# The diff review passes, then the worktree moves (the __MOVE__ line runs inside the reviewer, after the tree baseline). final-tree-check must see it.
TREE_MOVED_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': (n, o, ctx) => {
    __MOVE__
    return { verdict: 'pass', findings: [], notes: '', deferrals: [] };
  },
});
const p = changePayload(repo, { name: 'tree-moved-run', ownerIntent: 'TRIAGE-INTENT' });
const r = await runAsync('change', p);
const out = { outcome: r.result.outcome, summary: r.result.summary, recordWritten: fs.existsSync(recordFileFor(p.name)), endRows: endRows(p.name) };
console.log(JSON.stringify(out));
dropWorktree(repo, r.result);
});
"""

NEW_FILE_AFTER_REVIEW = "fs.writeFileSync(path.join(ctx.worktreePath, 'late.txt'), 'x\\n');"
COMMIT_AFTER_REVIEW = "gitIn(ctx.worktreePath, 'commit', '--allow-empty', '-m', 'late commit');"
ODD_NAMES_AFTER_REVIEW = (
    "fs.mkdirSync(path.join(ctx.worktreePath, 'newdir'), { recursive: true });"
    "fs.writeFileSync(path.join(ctx.worktreePath, 'newdir', 'inner.txt'), 'x\\n');"
    "fs.writeFileSync(path.join(ctx.worktreePath, 'odd name\\nline.txt'), 'y\\n');"
)


class FinalTreeCheckStopsARunThatMovedAfterTheReview(unittest.TestCase):
    def _run(self, label, move):
        return run_harness(label, TREE_MOVED_JS.replace("__MOVE__", move))

    def _assert_stopped(self, out):
        self.assertEqual(out["outcome"], "tree-moved")
        self.assertFalse(out["recordWritten"])
        self.assertEqual(out["endRows"], ["tree-moved"])
        self.assertIn("moved after the review: nothing is recorded", out["summary"])

    def test_an_untracked_file_written_after_the_review_ends_tree_moved_with_no_record(self):
        self._assert_stopped(self._run("tree-moved-untracked", NEW_FILE_AFTER_REVIEW))

    def test_a_commit_made_after_the_review_ends_tree_moved_with_no_record(self):
        self._assert_stopped(self._run("tree-moved-commit", COMMIT_AFTER_REVIEW))

    def test_a_new_directory_and_a_name_with_a_space_and_a_newline_still_move_the_tree(self):
        self._assert_stopped(self._run("tree-moved-odd-names", ODD_NAMES_AFTER_REVIEW))


# A reviewer's turn fails (no vote) beside a reviewer's finding: the round is incomplete, so the review ends with no repair and writes no triage rows.
PLAIN_PATH_FAILED_REVIEWER_JS = CHANGE_COMMON + r"""
runScenario(async () => {
script.fails = (n) => (n === "diff-review-neon" ? "the reviewer turn failed" : null);
scripted({
  implement: writes("a.txt"),
  "diff-review-opus": { verdict: "fail", findings: ["the duplicate check already runs in verify"], notes: "", deferrals: [] },
});
script.answer = () => "abort";
const p = changePayload(repo, { name: "plain-path-run", ownerIntent: "TRIAGE-INTENT" });
const r = await runAsync("change", p);
const rows = logRows().filter((x) => x.run === p.name);
console.log(JSON.stringify({ outcome: r.result.outcome, calls: r.calls.map((c) => c.name), stages: [...new Set(rows.map((x) => x.stage))].filter((s) => /triage|review/.test(String(s))), triageBriefs: r.calls.filter((c) => String((c.opts && c.opts.brief) || "").includes("finding-triage.md")).map((c) => c.name) }));
dropWorktree(repo, r.result);
});
"""


class AFailedReviewerTurnEndsTheReviewWithNoRepair(unittest.TestCase):
    # Changed with the incomplete-round rule: the failed reviewer makes the round incomplete, so the review ends review-failed before any repair. The genuine finding is not sent to a builder.
    def test_a_reviewer_turn_that_fails_beside_a_finding_writes_no_triage_rows_and_no_triage_brief(self):
        out = run_harness("plain-path-failed-reviewer", PLAIN_PATH_FAILED_REVIEWER_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["triageBriefs"], [])
        self.assertEqual([s for s in out["stages"] if "triage" in s], [])
        self.assertIn("reviewer-failed", out["stages"])
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], [])


# A closed, missing or malformed deferral beside a finding: the reviewer's fail is an invalid deferral, so the repair is the plain one.
# No triage brief, no triage rows and no assessment; the builder's edit is followed by a fresh review of the new commit.
DEFERRAL_PLAIN_JS = CHANGE_COMMON + r"""
runScenario(async () => {
__SETUP__
const briefs = [];
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [{ key: '__KEY__', text: 'a later change' }] },
  'fix-review-f1': (n, o, ctx) => { briefs.push({ name: n, brief: o.brief }); writes('b.txt')(n, o, ctx); return 'built b.txt'; },
  'assess-review-r2': () => { throw new Error('a plain repair never assesses'); },
  'fix-review-f2': () => { throw new Error('one plain repair is enough'); },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
const rows = logRows().filter((x) => x.run === p.name);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  briefs: briefs.map((b) => ({ name: b.name, triage: b.brief.includes('finding-triage.md') })),
  triageStages: [...new Set(rows.map((x) => x.stage))].filter((s) => /triage/.test(String(s))),
  deferRows: rows.filter((x) => x.stage === 'review-deferrals').map((x) => ({ outcome: x.outcome, reviewer: x.reviewer, reasons: x.reasons })),
}));
});
"""

# An adopt run whose reviewer fails with a declinable finding: adopt never repairs or assesses, so nothing is edited and no record is written.
ADOPT_FINDING_JS = ADOPT_FIXTURE + r"""
runScenario(async () => {
scripted({
  'diff-review-neon': { verdict: 'fail', findings: 'the duplicate check already runs in verify', notes: '', deferrals: [] },
  'fix-review-f1': () => { throw new Error('an adopt run never edits'); },
  'assess-review-r1': () => { throw new Error('an adopt run never assesses'); },
});
const p = changePayload(repo, { bar: 'shared', ownerIntent: 'ADOPT-INTENT-SENTINEL', adoptBranch: 'feat' });
const r = await runAsync('change', p);
dropWorktree(repo, r.result);
const rows = logRows().filter((x) => x.run === p.name);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  recordWritten: fs.existsSync(recordFileFor(p.name)),
  triageStages: [...new Set(rows.map((x) => x.stage))].filter((s) => /triage/.test(String(s))),
  adoptReviews: rows.filter((x) => x.stage === 'adopt').map((x) => x.reviews.map((v) => [v.name, v.verdict])),
}));
});
"""

class DeferralsBesideAFindingStayOnThePlainRepair(unittest.TestCase):
    CASES = [
        ("closed", "WORK-77", "setPlaneItem('WORK-77', { state: 'Done', group: 'completed' });", "defer-closed"),
        ("missing", "WORK-88", "setPlaneState({ missing: ['WORK-88'] });", "defer-plane-key"),
        ("malformed", "nope", "", "defer-malformed"),
    ]

    def test_a_closed_missing_or_malformed_deferral_takes_the_plain_repair_with_no_triage(self):
        for label, key, setup, reason in self.CASES:
            with self.subTest(case=label):
                js = DEFERRAL_PLAIN_JS.replace("__SETUP__", setup).replace("__KEY__", key)
                out = run_harness(f"finding-triage-deferral-{label}", js)
                self.assertEqual(out["outcome"], "completed")
                self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], ["fix-review-f1"])
                self.assertFalse([c for c in out["calls"] if c.startswith("assess")])
                self.assertEqual(sorted(c for c in out["calls"] if c.startswith("diff-review")), ["diff-review-neon", "diff-review-neon-f1", "diff-review-opus", "diff-review-opus-f1"])
                self.assertEqual(out["briefs"], [{"name": "fix-review-f1", "triage": False}])
                self.assertEqual(out["triageStages"], [])
                self.assertEqual(out["deferRows"], [{"outcome": "refused", "reviewer": "neon", "reasons": [reason]}])


class AdoptRefusesAFailedReviewWithAFindingAndEditsNothing(unittest.TestCase):
    def test_an_adopt_run_with_a_declinable_finding_and_a_failed_vote_ends_review_failed_with_no_edit_and_no_record(self):
        out = run_harness("finding-triage-adopt-finding", ADOPT_FINDING_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual([c for c in out["calls"] if c.startswith(("fix-", "assess"))], [])
        self.assertEqual(sorted(c for c in out["calls"] if c.startswith("diff-review")), ["diff-review-neon", "diff-review-opus"])
        self.assertEqual(out["adoptReviews"], [[["opus", "pass"], ["neon", "fail"]]])


# A review finding that the builder's fix does not settle: the review fails again, so the run asks the owner (repair-stop-review-r<n>).
# With "continue" the fix runs again and a new review round clears it; with "abort" the run stops and writes no change record.
UNFIXED_FINDING_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const FAIL = { verdict: 'fail', findings: ['the duplicate check already runs in verify'], notes: '', deferrals: [] };
const PASS = { verdict: 'pass', findings: [], notes: '', deferrals: [] };
const fixes = (name, o, ctx) => {
  writes(name.replace(/[^a-z0-9]/gi, '_') + '.txt')(name, o, ctx);
  const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
  return { dispositions: refs.map((ref) => ({ ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the file is written' })) };
};
scripted({ implement: writes('a.txt'), 'diff-review-*': (n) => (n.includes('-f2') ? PASS : FAIL), 'fix-review-f*': fixes });
script.answer = (name) => (name.startsWith('repair-stop') ? ANSWER : 'approve');
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
const recordFile = recordFileFor(r.result.name);
const rec = fs.existsSync(recordFile) ? JSON.parse(fs.readFileSync(recordFile, 'utf8')) : null;
console.log(JSON.stringify({ outcome: r.result.outcome, asks: asks.map((a) => a.name), hasRecord: rec !== null, hasTriage: rec ? Object.prototype.hasOwnProperty.call(rec, 'triage') : null, triageSchema: rec ? rec.triageSchema : null }));
});
"""


class AnUnfixedFindingStopsAtAnOwnerCard(unittest.TestCase):
    def test_abort_at_the_card_ends_review_failed_with_no_record(self):
        out = run_harness("unfixed-finding-abort", UNFIXED_FINDING_JS.replace("ANSWER", "'abort'"))
        self.assertEqual(out["asks"], ["repair-stop-review-r2"])
        self.assertEqual(out["outcome"], "review-failed")
        self.assertFalse(out["hasRecord"])

    def test_continue_clears_only_through_a_new_review_round(self):
        out = run_harness("unfixed-finding-continue", UNFIXED_FINDING_JS.replace("ANSWER", "'continue'"))
        self.assertEqual(out["asks"], ["repair-stop-review-r2"])
        self.assertEqual(out["outcome"], "completed")
        self.assertFalse(out["hasTriage"])
        self.assertEqual(out["triageSchema"], 1)


if __name__ == "__main__":
    unittest.main()
