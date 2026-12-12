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

import copy
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_lib import CHANGE_COMMON, MODELS  # noqa: E402
from test_t3_workflows import run_harness  # noqa: E402
from test_merge_gate_triage import PRELUDE_JS, scenario  # noqa: E402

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
const rec = recordOf(r.result);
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

TRIAGE_UNCHANGED_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const briefs = {};
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  // both replies leave the tree alone and settle nothing: an empty list of dispositions
  'fix-review-f1': (n, o) => { briefs.f1 = o.brief; return { dispositions: [] }; },
  'fix-review-f2': (n, o) => { briefs.f2 = o.brief; return { dispositions: [] }; },
  'fix-review-f3': () => { throw new Error('a third edit must not run'); },
});
script.answer = (name) => (name === 'repair-stop-review-nochange-n1' ? { choice: 'continue', note: 'NOTE-ONE' } : name === 'repair-stop-review-nochange-n2' ? { choice: 'abort' } : 'approve');
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  endRows: endRows(p.name),
  asks: asks.filter((a) => a.name.startsWith('repair-stop-review-nochange')).map((a) => ({ name: a.name, title: a.opts.title })),
  notifiedRows: logRows().filter((x) => x.run === p.name && x.outcome === 'ask-notified').map((x) => ({ ask: x.ask, mover: x.mover })),
  noteInF1: String(briefs.f1 ?? '').includes('NOTE-ONE'),
  noteInF2: String(briefs.f2 ?? '').includes('NOTE-ONE'),
  reviewRows: logRows().filter((x) => x.run === p.name && x.stage === 'diff-review').map((x) => x.outcome),
  triageRows: logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => x.outcome),
  reviewTriageOutstanding: logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => x.outstanding),
}));
});
"""

TRIAGE_MIXED_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const FAIL = { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] };
const refsOf = (brief) => [...brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
const briefs = {};
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': FAIL,
  'diff-review-neon-f1': (n, o) => { briefs.round2 = o.brief; return FAIL; },
  'diff-review-opus': { verdict: 'pass', findings: [], notes: '', deferrals: [] },
  'diff-review-opus-f1': { verdict: 'pass', findings: [], notes: '', deferrals: [] },
  // round 1: one real fix (a commit of a new file) and one decline; the tree moves, so the new commit is reviewed again
  'fix-review-f1': (n, o, ctx) => {
    writes('b.txt')(n, o, ctx);
    const refs = refsOf(o.brief);
    return { dispositions: refs.map((ref, i) => (i === 0
      ? { ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the new file is written and the check runs' }
      : { ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'evidence for the second finding', check: '' })) };
  },
  // round 2: the same invalid finding comes back on the new head; a read-only assessment declines it
  'assess-review-r2': (n, o) => ({ dispositions: refsOf(o.brief).map((ref) => ({ ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'the check already runs in verify', check: '' })) }),
  'fix-review-f2': () => { throw new Error('no second edit may run after a clearing assessment'); },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
const rec = recordOf(r.result);
expectLimitsSeen(['assess'], 'the mixed run');
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  endRows: endRows(p.name),
  triageRound: rec && rec.triage ? rec.triage.round : null,
  outcomes: rec && rec.triage ? rec.triage.dispositions.map((d) => d.outcome) : [],
  history: rec && rec.triageHistory ? rec.triageHistory.map((h) => h.result) : [],
  round2Prompt: String(briefs.round2 ?? ''),
  assessDecisionRows: logRows().filter((x) => x.run === p.name && x.stage === 'triage-decision' && x.phase === 'assess').map((x) => x.outcome),
  triageRows: logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => [x.phase, x.attempt, x.outcome]),
}));
});
"""


# A first reply that is not a disposition list: the repair stops on the same commit, with Abort, and no second review.
TRIAGE_MALFORMED_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': () => ({ dispositions: 'not a list' }),
  'fix-review-f2': () => { throw new Error('a second edit must not run after Abort'); },
});
script.answer = (name) => (name === 'repair-stop-review-nochange-n1' ? { choice: 'abort' } : 'approve');
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  endRows: endRows(p.name),
  asks: asks.filter((a) => a.name.startsWith('repair-stop-review-nochange')).map((a) => a.name),
  notifiedRows: logRows().filter((x) => x.run === p.name && x.outcome === 'ask-notified').map((x) => ({ ask: x.ask, mover: x.mover })),
  triageRows: logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => x.outcome),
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

# A first reply that claims a fix, or leaves one open, and edits nothing: the repair stops on the same commit, as a malformed reply does.
TRIAGE_FIRST_REPLY_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': (n, o) => {
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref, i) => (i === 0 ? __FIRST__ : { ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'evidence', check: '' })) };
  },
  'fix-review-f2': () => { throw new Error('a second edit must not run after Abort'); },
});
script.answer = (name) => (name === 'repair-stop-review-nochange-n1' ? { choice: 'abort' } : 'approve');
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  endRows: endRows(p.name),
  asks: asks.filter((a) => a.name.startsWith('repair-stop-review-nochange')).map((a) => a.name),
  triageRows: logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => x.outcome),
}));
});
"""
FIXED_CLAIM_JS = "{ ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the check passes' }"
UNRESOLVED_CLAIM_JS = "{ ref, outcome: 'unresolved', test: '', section: '', scope: '', reason: 'a real fix is needed: the guard is missing', check: '' }"


def _first_reply_js(first: str) -> str:
    return TRIAGE_FIRST_REPLY_JS.replace("__FIRST__", first)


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


# Round 2 is assessed read-only, and that assessment leaves a new untracked file behind: the tree moved, so the run ends review-failed.
TRIAGE_ASSESS_MOVES_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const FAIL = { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] };
const refsOf = (brief) => [...brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': FAIL,
  'diff-review-neon-f1': FAIL,
  'diff-review-opus': { verdict: 'pass', findings: [], notes: '', deferrals: [] },
  'diff-review-opus-f1': { verdict: 'pass', findings: [], notes: '', deferrals: [] },
  'fix-review-f1': (n, o, ctx) => {
    writes('b.txt')(n, o, ctx);
    return { dispositions: refsOf(o.brief).map((ref, i) => (i === 0
      ? { ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the new file is written' }
      : { ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'evidence for the second finding', check: '' })) };
  },
  'assess-review-r2': (n, o, ctx) => {
    fs.writeFileSync(path.join(ctx.worktreePath, 'c.txt'), 'moved\n');
    return { dispositions: refsOf(o.brief).map((ref) => ({ ref, outcome: 'declined', test: 'useful', section: '', scope: '', reason: 'the check already runs in verify', check: '' })) };
  },
  'fix-review-f2': () => { throw new Error('no second edit may run after a moved assessment'); },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({
  outcome: r.result.outcome,
  calls: r.calls.map((c) => c.name),
  endRows: endRows(p.name),
  triageRows: logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => [x.phase, x.attempt, x.outcome]),
}));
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

# The first run completes; a second run that replays its journal must not write the triage-decision rows again.
TRIAGE_REPLAY_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const FAIL = { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] };
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': FAIL,
  'fix-review-f1': (n, o) => {
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref, i) => ({ ref, outcome: 'declined', test: i === 0 ? 'useful' : 'real', section: '', scope: '', reason: `evidence for finding ${i + 1}`, check: '' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const first = await runAsync('change', p);
const journal = JSON.parse(JSON.stringify(script.journal));
const agents = JSON.parse(JSON.stringify(script.agentOutcomes));
const rowsBefore = logRows().filter((x) => x.run === p.name && x.stage === 'triage-decision').length;
script.replayJournal = journal;
script.agentReplay = agents;
let second;
try { second = await runAsync('change', p); } finally { script.replayJournal = null; script.agentReplay = null; }
const rowsAfter = logRows().filter((x) => x.run === p.name && x.stage === 'triage-decision').length;
const joinRows = () => logRows().filter((x) => x.run === p.name && (x.stage === 'triage-decision' || x.stage === 'review-triage')).map((x) => JSON.stringify([x.stage, x.outcome, x.phase, x.attempt, x.review_round, x.head, x.ref ?? null, x.outstanding ?? null]));
const joinBefore = joinRows();
dropWorktree(repo, second.result);
console.log(JSON.stringify({ firstOutcome: first.result.outcome, secondOutcome: second.result.outcome, rowsBefore, rowsAfter, joinBefore, joinAfter: joinRows() }));
});
"""

# The same main case on the shared bar: the summary must carry counts and the record pointer, never a reason.
TRIAGE_SHARED_JS = TRIAGE_MAIN_JS.replace("changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' })", "changePayload(repo, { ownerIntent: 'TRIAGE-INTENT', bar: 'shared' })")

# The writer's full record for the main case, handed to merge-gate below (the record itself, not a fixture).
TRIAGE_FULL_JS = CHANGE_COMMON + r"""
runScenario(async () => {
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': (n, o) => {
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref, i) => ({ ref, outcome: 'declined', test: i === 0 ? 'useful' : 'real', section: '', scope: '', reason: `evidence for finding ${i + 1}`, check: '' })) };
  },
});
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await done(p);
console.log(JSON.stringify({ outcome: r.result.outcome, fullRecord: recordOf(r.result) }));
});
"""


class WriterRecordThroughMergeGate(unittest.TestCase):
    """Check 4: the record the writer wrote goes into merge-gate. The owner card carries both reasons, Hold stops the merge,
    and a record with one reason deleted is refused before any card. The adopt priorRecord reader is not run here."""

    def test_the_writer_record_shows_both_reasons_on_the_card_holds_and_refuses_when_one_reason_is_deleted(self):
        out = run_harness("finding-triage-e2e-writer", TRIAGE_FULL_JS)
        self.assertEqual(out["outcome"], "completed")
        rec = out["fullRecord"]
        self.assertEqual(rec["triage"]["round"], 1)
        # merge-gate reads the check-in result the way the fixture does (a passed check-in on the reviewed head)
        rec["checkin"] = {"state": "passed", "head": rec["head"]}
        rec["planeItem"] = "PROJ-41"
        missing = copy.deepcopy(rec)
        missing["triage"]["dispositions"][1]["reason"] = ""
        scenario("finding-triage-e2e-gate", r"""
const held = await gate(REC, { choice: 'hold', reason: 'not yet' });
same([held.merged, held.outcome], [false, 'held:hold'], 'the writer record: Hold stops the merge');
same(mergeList(), [], 'nothing merged on Hold');
const cards = approve();
same(cards.length, 1, 'the owner is asked once');
const title = cards[0].opts.title;
const at = title.indexOf(marker);
if (at < 0) fail(`the card has no private marker: ${title}`);
for (const w of ['evidence for finding 1', 'evidence for finding 2']) if (!title.slice(at).includes(w)) fail(`the card lacks ${w}: ${title}`);
const refused = await gate(MISSING, { choice: 'merge' });
same(refused.merged, false, 'a record with one reason deleted is refused');
if (!String(refused.outcome).startsWith('blocked: change-record')) fail(`the refusal is not a change-record block: ${refused.outcome}`);
same(approve().length, 0, 'the refused record never reaches an owner card');
""", rec, "const MISSING = " + json.dumps(missing) + ";\n")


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

    def test_two_unchanged_incomplete_replies_stop_on_distinct_agent_cards_without_a_third_edit(self):
        out = run_harness("finding-triage-unchanged", TRIAGE_UNCHANGED_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        calls = out["calls"]
        # one review of each reviewer, two builder replies (the second after Continue), and no third edit or review
        self.assertEqual(sorted(c for c in calls if c.startswith("diff-review")), ["diff-review-neon", "diff-review-opus"])
        self.assertEqual([c for c in calls if c.startswith("fix-")], ["fix-review-f1", "fix-review-f2"])
        self.assertFalse(any("assess" in c for c in calls))
        # two distinct stop cards, each routed to the agent gate and titled as one
        self.assertEqual([a["name"] for a in out["asks"]], ["repair-stop-review-nochange-n1", "repair-stop-review-nochange-n2"])
        for a in out["asks"]:
            self.assertTrue(a["title"].startswith("Agent gate, not yours: "), a["title"])
        self.assertEqual([r["ask"] for r in out["notifiedRows"] if r["ask"].startswith("repair-stop-review-nochange")],
                         ["repair-stop-review-nochange-n1", "repair-stop-review-nochange-n2"])
        for r in out["notifiedRows"]:
            if r["ask"].startswith("repair-stop-review-nochange"):
                self.assertEqual(r["mover"], "agent")
        # the note is used once: on the second builder call only
        self.assertFalse(out["noteInF1"])
        self.assertTrue(out["noteInF2"])
        # one review-triage row per builder attempt (no duplicate row on the unchanged replies), each labelled incomplete
        self.assertEqual(out["triageRows"], ["incomplete", "incomplete"])
        # each unchanged attempt lists both refs as outstanding: neither was settled
        self.assertEqual([len(x) for x in out["reviewTriageOutstanding"]], [2, 2])
        self.assertEqual(out["reviewTriageOutstanding"][0], out["reviewTriageOutstanding"][1])

    def test_mixed_round_two_assessment_declines_the_invalid_finding_and_finishes_with_no_third_review(self):
        out = run_harness("finding-triage-mixed", TRIAGE_MIXED_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertEqual(out["endRows"], ["completed"])
        calls = out["calls"]
        self.assertEqual([c for c in calls if c.startswith("fix-")], ["fix-review-f1"])
        self.assertEqual(sorted(c for c in calls if c.startswith("assess")), ["assess-review-r2"])
        self.assertEqual(sorted(c for c in calls if c.startswith("diff-review-neon")), ["diff-review-neon", "diff-review-neon-f1"])
        self.assertEqual(out["triageRound"], 2)
        self.assertEqual(out["outcomes"], ["declined", "declined"])
        # the round-1 attempt that changed the tree is kept as non-binding history, and shown to the next review
        self.assertEqual(out["history"], ["changed"])
        self.assertIn("Earlier attempts (non-binding", out["round2Prompt"])
        self.assertIn("fix 1 at", out["round2Prompt"])

    def test_the_repair_brief_asks_for_the_sweep_and_says_regressions_are_in_scope(self):
        out = run_harness("finding-triage-fix-brief", TRIAGE_MAIN_JS)
        brief = out["fixBrief"]
        self.assertIn("Reproduce and sweep", brief)
        self.assertIn("Regressions are in scope", brief)

    def test_ordinary_diff_reviewers_are_asked_for_findings_as_an_array_with_notes_apart(self):
        out = run_harness("finding-triage-brief", TRIAGE_MAIN_JS)
        brief = out["neonBrief"]
        self.assertIn("an array with one string per blocking finding", brief)
        self.assertIn("`notes` (anything else the builder should know", brief)

    def test_triaged_personal_summary_opens_with_counts_and_record_and_keeps_reasons_behind_the_marker(self):
        out = run_harness("finding-triage-summary", TRIAGE_MAIN_JS)
        summary = out["summary"]
        marker = "\n--- private reasons (not for notices) ---\n"
        head = summary[:600]
        self.assertIn("2 declined", head)
        self.assertIn("Change record:", head)
        self.assertLess(summary.index("2 declined"), summary.index(marker))
        self.assertIn("evidence for finding 1", summary[summary.index(marker):])


    def test_a_malformed_first_reply_stops_on_the_same_commit_with_an_agent_card_and_no_second_review(self):
        out = run_harness("finding-triage-malformed", TRIAGE_MALFORMED_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        calls = out["calls"]
        self.assertEqual(sorted(c for c in calls if c.startswith("diff-review")), ["diff-review-neon", "diff-review-opus"])
        self.assertEqual([c for c in calls if c.startswith("fix-")], ["fix-review-f1"])
        self.assertEqual(out["asks"], ["repair-stop-review-nochange-n1"])
        self.assertEqual([r for r in out["notifiedRows"] if r["ask"] == "repair-stop-review-nochange-n1"], [{"ask": "repair-stop-review-nochange-n1", "mover": "agent"}])
        self.assertEqual(out["triageRows"], ["reply-failed"])

    def test_an_unreadable_deferral_with_a_finding_ends_plane_failed_and_no_builder_repairs(self):
        out = run_harness("finding-triage-plane-down", TRIAGE_PLANE_DOWN_JS)
        self.assertEqual(out["outcome"], "plane-failed")
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], [])

    def test_a_fixed_claim_with_no_edit_stops_on_the_same_commit_with_an_agent_card(self):
        self._assert_same_commit_stop(run_harness("finding-triage-fixed-no-diff", _first_reply_js(FIXED_CLAIM_JS)))

    def test_an_unresolved_first_reply_with_no_edit_stops_on_the_same_commit_with_an_agent_card(self):
        self._assert_same_commit_stop(run_harness("finding-triage-unresolved", _first_reply_js(UNRESOLVED_CLAIM_JS)))

    def _assert_same_commit_stop(self, out):
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        self.assertEqual(sorted(c for c in out["calls"] if c.startswith("diff-review")), ["diff-review-neon", "diff-review-opus"])
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], ["fix-review-f1"])
        self.assertEqual(out["asks"], ["repair-stop-review-nochange-n1"])
        self.assertEqual(out["triageRows"], ["incomplete"])

    def test_a_verify_cache_left_in_the_tree_never_enters_the_repair_commit(self):
        out = run_harness("finding-triage-cache", TRIAGE_CACHE_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertEqual(out["files"], ["b.txt"])

    def test_a_repair_that_only_removes_a_baseline_file_ends_review_failed_with_no_second_review(self):
        out = run_harness("finding-triage-baseline-only", TRIAGE_BASELINE_ONLY_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        self.assertFalse(any(c.startswith("diff-review") and c.endswith("-f1") for c in out["calls"]))

    def test_assessment_and_repair_attempts_write_triage_decision_rows_and_review_triage_rows_with_phase(self):
        out = run_harness("finding-triage-rows", TRIAGE_MIXED_JS)
        self.assertEqual(out["assessDecisionRows"], ["declined", "declined"])  # one row per ref: both round-2 findings
        self.assertIn(["fix", 1, "changed"], out["triageRows"])
        self.assertIn(["assess", 2, "cleared"], out["triageRows"])

    def test_an_assessment_that_moves_the_tree_ends_review_failed_with_no_further_edit(self):
        out = run_harness("finding-triage-assess-moves", TRIAGE_ASSESS_MOVES_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], ["fix-review-f1"])
        self.assertIn(["assess", 2, "changed"], out["triageRows"])

    def test_a_tracked_change_left_by_verify_ends_verify_failed_before_any_review(self):
        out = run_harness("finding-triage-verify-dirty", TRIAGE_VERIFY_DIRTY_JS)
        # finish() writes no end row on this path, so the outcome and the absence of any review are the proof
        self.assertEqual(out["outcome"], "verify-failed")
        self.assertFalse(any(c.startswith("diff-review") for c in out["calls"]))

    def test_replaying_the_same_journal_writes_no_second_set_of_triage_decision_rows(self):
        out = run_harness("finding-triage-replay", TRIAGE_REPLAY_JS)
        self.assertEqual(out["firstOutcome"], "completed")
        self.assertEqual(out["secondOutcome"], "completed")
        self.assertGreater(out["rowsBefore"], 0)
        self.assertEqual(out["rowsAfter"], out["rowsBefore"])
        # the replay leaves every review-triage and triage-decision row identical: same phase, attempt, round, head, ref and outstanding
        self.assertEqual(out["joinAfter"], out["joinBefore"])

    def test_a_shared_bar_summary_is_counts_only_and_carries_no_reason(self):
        out = run_harness("finding-triage-shared", TRIAGE_SHARED_JS)
        summary = out["summary"]
        self.assertEqual(out["outcome"], "completed")
        self.assertIn("2 declined", summary)
        self.assertIn("Change record:", summary)
        self.assertNotIn("evidence for finding", summary)
        self.assertNotIn("private reasons", summary)
        self.assertNotIn("all reviewers passed", summary.lower())



# The tail of the shared three-reviewer case: the writer record goes to merge-gate and to the adopt priorRecord reader, both with and without a blanked reason.
BOTH_READERS_TAIL_JS = r"""
const rec=recordOf(r.result);
same(rec.reviews.length,3,'three votes');
rec.checkin={state:'passed',head:rec.head};
rec.planeItem='PROJ-41';
const good=await gate(rec,{choice:'hold',reason:'test'});
const title=approve()[0].opts.title;
const reasons=rec.triage.dispositions.map(d=>d.reason);
same(reasons.length,2,'two reasons');
for(const reason of reasons) if(!title.includes(reason))fail('a reason is missing from the card');
const bad=JSON.parse(JSON.stringify(rec));
bad.triage.dispositions[1].reason='';
const refused=await gate(bad,{choice:'hold'});
same(approve().length,0,'no card for the refused record');
same(mergeList(),[],'nothing merged');
reset();
const prior=recordFileFor(p.name);
fs.writeFileSync(prior,JSON.stringify(bad));
const ad=await runAsync('change',changePayload(repo,{bar:'shared',adoptBranch:r.result.branch,priorRecord:prior,planeItem:p.planeItem}));
const row=logRows().find(x=>x.stage==='load-prior-record' && x.outcome==='adopt-failed');
if(!row) fail('the adopt reader wrote no refusal row');
console.log(JSON.stringify({writer:r.result.outcome,votes:rec.reviews.map(v=>v.verdict),reasonsOnCard:reasons.length,gate:good.outcome,missingReasonGate:refused.outcome,adoptOutcome:ad.result.outcome,missingReasonAdopt:String(row.detail),adoptAgentCalls:ad.calls.length}));
});
"""


class ThreeReviewersBothReaders(unittest.TestCase):
    """The shared three-reviewer case on a temporary models fixture with a third reviewer: two pass, one flags two findings.
    Both reasons reach the owner card and Hold works. With one reason blanked, merge-gate refuses before any card, and the adopt
    priorRecord reader refuses the same record before any agent call."""

    def test_both_reasons_reach_the_card_hold_works_and_a_blank_reason_is_refused_by_both_readers(self):
        with tempfile.TemporaryDirectory() as td:
            models = json.loads(MODELS.read_text(encoding="utf-8"))
            if len(models["reviewers"]) == 2:
                models["reviewers"].append(dict(models["reviewers"][0], name="third", label="Scratch reviewer"))
            fixture = Path(td) / "models.json"
            fixture.write_text(json.dumps(models), encoding="utf-8")
            body = TRIAGE_FULL_JS.split("console.log(JSON.stringify({ outcome: r.result.outcome, fullRecord:")[0].replace(
                "ownerIntent: 'TRIAGE-INTENT'", "ownerIntent: 'TRIAGE-INTENT', bar: 'shared', planeItem: 'PROJ-41'")
            out = run_harness("finding-triage-three-reviewers", body + PRELUDE_JS + BOTH_READERS_TAIL_JS, models=fixture)
        self.assertEqual(out["writer"], "completed")
        self.assertEqual(sorted(out["votes"]), ["fail", "pass", "pass"])
        self.assertEqual(out["reasonsOnCard"], 2)
        self.assertEqual(out["gate"], "held:hold")
        self.assertTrue(out["missingReasonGate"].startswith("blocked: change-record"), out["missingReasonGate"])
        self.assertEqual(out["adoptOutcome"], "adopt-failed")
        self.assertIn("pass from every reviewer", out["missingReasonAdopt"])
        self.assertEqual(out["adoptAgentCalls"], 0)


class CleanedFixRowsJoinTheRecord(unittest.TestCase):
    """A cleared fix attempt: its review-triage row has no outstanding refs, and each triage-decision row joins it on phase, attempt, round and head."""

    def test_a_cleared_fix_writes_fix_phase_rows_joined_to_the_record_with_no_outstanding_refs(self):
        out = run_harness("finding-triage-rows-cleared", TRIAGE_MAIN_JS)
        review = [x for x in out["decisionRows"] if x["stage"] == "review-triage"]
        decisions = [x for x in out["decisionRows"] if x["stage"] == "triage-decision"]
        self.assertEqual([(x["phase"], x["attempt"], x["outcome"], x["outstanding"]) for x in review], [("fix", 1, "cleared", [])])
        self.assertEqual((review[0]["review_round"], review[0]["head"]), (1, out["recordHead"]))
        self.assertEqual(len(decisions), 2)
        for x in decisions:
            self.assertEqual((x["phase"], x["attempt"], x["review_round"], x["head"]), ("fix", 1, 1, out["recordHead"]))
        self.assertEqual(sorted(x["ref"] for x in decisions), sorted(out["recordRefs"]))
        self.assertEqual(sorted(x["outcome"] for x in decisions), ["declined", "declined"])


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


# Two unchanged replies in a row. Each one claims a fix it did not make, and declines the other finding with a reason.
FIXED_CLAIM_NO_EDIT_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const LONG = 'L'.repeat(2500);
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': (n, o) => {
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: [
      { ref: refs[0], outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the check passes' },
      { ref: refs[1], outcome: 'declined', test: 'useful', section: '', scope: '', reason: LONG + ' first', check: '' },
    ] };
  },
  'fix-review-f2': (n, o) => {
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: [
      { ref: refs[0], outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the check passes' },
      { ref: refs[1], outcome: 'declined', test: 'useful', section: '', scope: '', reason: LONG + ' second', check: '' },
    ] };
  },
  'fix-review-f3': () => { throw new Error('a third edit must not run'); },
});
script.answer = (name) => (name === 'repair-stop-review-nochange-n1' ? { choice: 'continue', note: '' } : name === 'repair-stop-review-nochange-n2' ? { choice: 'abort' } : 'approve');
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const first = await runAsync('change', p);
const cuts = () => logRows().filter((x) => x.run === p.name && x.stage === 'input-cut').map((x) => ({ field: x.field, limit: x.limit, original: x.original }));
const cutRows = cuts();
const reviewRows = logRows().filter((x) => x.run === p.name && x.stage === 'review-triage').map((x) => ({ attempt: x.attempt, outstanding: x.outstanding }));
const stopTitles = asks.filter((a) => a.name.startsWith('repair-stop-review-nochange')).map((a) => a.opts.title);
const endsFirst = endRows(p.name);
// Replay the same journal: the history cut is written once, from inside its journaled step.
const journal = JSON.parse(JSON.stringify(script.journal));
const agents = JSON.parse(JSON.stringify(script.agentOutcomes));
script.replayJournal = journal;
script.agentReplay = agents;
let second;
try { second = await runAsync('change', p); } finally { script.replayJournal = null; script.agentReplay = null; }
dropWorktree(repo, second.result);
console.log(JSON.stringify({ outcome: first.result.outcome, calls: first.calls.map((c) => c.name), cutRows, cutRowsAfterReplay: cuts(), reviewRows, stopTitles, endRows: endsFirst }));
});
"""


class UnchangedRepliesKeepOutstandingRefsAndLogTheHistoryCut(unittest.TestCase):
    def test_a_claimed_fix_with_no_edit_stays_outstanding_on_the_card_and_the_row_and_a_long_history_cut_is_logged_once(self):
        out = run_harness("finding-triage-outstanding-history", FIXED_CLAIM_NO_EDIT_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["endRows"], ["review-failed"])
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], ["fix-review-f1", "fix-review-f2"])
        # the claimed fix is not a decline: its ref stays outstanding on each unchanged attempt, the declined ref is settled
        self.assertEqual([len(r["outstanding"]) for r in out["reviewRows"]], [1, 1])
        self.assertIn(out["reviewRows"][0]["outstanding"][0], out["stopTitles"][0])
        self.assertNotIn("the reply was not usable", out["stopTitles"][0])
        # the history held two long reasons, so the copy shown to the card was cut: one input-cut row, and none more after a replay
        self.assertTrue(any(c["field"] == "triage-history" and c["original"] > 4000 for c in out["cutRows"]), out["cutRows"])
        self.assertEqual(out["cutRowsAfterReplay"], out["cutRows"])


# A review repair whose first attempt leaves its finding unresolved; the churn judge says progress, so the owner is asked whether to go on past the budget (1 ms here).
BUDGET_HISTORY_JS = CHANGE_COMMON + r"""
runScenario(async () => {
process.env.CHANGE_REPAIR_BUDGET_MS = '1';
const REASON = 'a real fix is needed: the guard is missing';
scripted({
  implement: writes('a.txt'),
  'diff-review-neon': { verdict: 'fail', findings: ['the duplicate check already runs in verify', 'a case no caller reaches'], notes: '', deferrals: [] },
  'fix-review-f1': (n, o) => {
    const refs = [...o.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref) => ({ ref, outcome: 'unresolved', test: '', section: '', scope: '', reason: REASON, check: '' })) };
  },
  'fix-review-f2': () => { throw new Error('the owner stopped the repair: no second edit'); },
});
queueChurn('progress');
script.answer = (name) => (name.startsWith('repair-budget-review') ? { choice: 'abort' } : 'approve');
const p = changePayload(repo, { ownerIntent: 'TRIAGE-INTENT' });
const r = await runAsync('change', p);
const cards = asks.filter((a) => a.name.startsWith('repair-budget-review'));
const title = cards.length ? cards[0].opts.title : '';
const marker = '\n--- private reasons (not for notices) ---\n';
const at = title.indexOf(marker);
console.log(JSON.stringify({ outcome: r.result.outcome, calls: r.calls.map((c) => c.name), budgetCards: cards.map((a) => a.name), publicPart: at < 0 ? title : title.slice(0, at), privatePart: at < 0 ? '' : title.slice(at + marker.length) }));
dropWorktree(repo, r.result);
});
"""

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


class BudgetCardCarriesEarlierAttemptsBehindTheMarker(unittest.TestCase):
    def test_the_review_budget_card_keeps_earlier_attempts_behind_the_private_marker_and_they_clear_nothing(self):
        out = run_harness("finding-triage-budget-history", BUDGET_HISTORY_JS)
        self.assertEqual(out["outcome"], "review-failed")
        self.assertEqual(out["budgetCards"], ["repair-budget-review-nochange-f1"])
        self.assertNotIn("Earlier attempts", out["publicPart"])
        self.assertIn("Earlier attempts (non-binding", out["privatePart"])
        self.assertIn("- fix 1 at ", out["privatePart"])
        self.assertIn("(review round 1)", out["privatePart"])
        self.assertNotIn("fix-review-f2", out["calls"])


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


# A reviewer's turn fails (no vote) beside a reviewer's finding: triage is not eligible, so the repair is the plain one and writes no triage rows.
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


class AFailedReviewerTurnTakesThePlainRepairPath(unittest.TestCase):
    def test_a_reviewer_turn_that_fails_beside_a_finding_writes_no_triage_rows_and_no_triage_brief(self):
        out = run_harness("plain-path-failed-reviewer", PLAIN_PATH_FAILED_REVIEWER_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertEqual(out["triageBriefs"], [])
        self.assertEqual([s for s in out["stages"] if "triage" in s], [])
        self.assertIn("reviewer-failed", out["stages"])
        self.assertEqual([c for c in out["calls"] if c.startswith("fix-")], ["fix-review-f1"])


if __name__ == "__main__":
    unittest.main()
