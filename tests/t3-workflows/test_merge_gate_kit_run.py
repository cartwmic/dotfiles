#!/usr/bin/env python3
"""merge-gate takes a finished kit `change` run as its proof (payload `kitRun`), the way it takes a T3 `change` record (payload `changeRecord`).

Same strict stand-in for the T3 runtime as test_t3_workflows.py (its PRELUDE). Stand-ins for the kit's `workflows` (prints a canned `show`) and `change` (its `review-packet` refuses
when the checkout it is given is not at the head the canned run was verified on, the one property the gate relies on). The PR head is a real commit in a real git repo, fetched
by the gate from `refs/pull/7/head` of a local remote (MERGE_GATE_KIT_REMOTE), so the checkout the gate builds is real.

    python3 tests/t3-workflows/test_merge_gate_kit_run.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_t3_workflows import run_harness  # noqa: E402

KIT = r"""
const { execFileSync } = require('node:child_process');
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { cwd, encoding: 'utf8' }).trim();
// The PR's repo: one commit is the PR head (refs/pull/7/head), a second one is "another head".
const remote = path.join(tmpRoot, 'kit-remote');
fs.mkdirSync(remote);
git(remote, 'init', '-q');
fs.writeFileSync(path.join(remote, 'f.txt'), 'one\n');
git(remote, 'add', '.'); git(remote, 'commit', '-q', '-m', 'one');
const BASE = git(remote, 'rev-parse', 'HEAD');
fs.writeFileSync(path.join(remote, 'f.txt'), 'two\n');
git(remote, 'commit', '-q', '-am', 'two');
const PRHEAD = git(remote, 'rev-parse', 'HEAD');
git(remote, 'update-ref', 'refs/pull/7/head', PRHEAD);
process.env.MERGE_GATE_KIT_REMOTE = remote;
const OTHER = 'c'.repeat(40);

// `workflows show RUN --view full`: prints the file KIT_FAKE_SHOW names, or fails as KIT_FAKE_MODE says.
const showFile = path.join(tmpRoot, 'kit-show.json');
const kitCalls = path.join(tmpRoot, 'kit-calls.log');
process.env.KIT_FAKE_SHOW = showFile;
process.env.KIT_FAKE_CALLS = kitCalls;
process.env.MERGE_GATE_WORKFLOWS_BIN = fakeBin('workflows', `echo "workflows $@" >> "$KIT_FAKE_CALLS"
case "$KIT_FAKE_MODE" in fail) exit 1;; garbage) echo 'not json'; exit 0;; esac
cat "$KIT_FAKE_SHOW"`);
// `change review-packet`: refuses unless the repo path in the piped show is a git checkout at the head the run was verified on (show.result.verified_head, a field only this stand-in reads).
const changeScript = path.join(tmpRoot, 'fake-change.js');
fs.writeFileSync(changeScript, `const fs = require('fs'); const { execFileSync } = require('child_process');
const show = JSON.parse(fs.readFileSync(0, 'utf8'));
const repo = show.result.initial_input.repo;
fs.appendFileSync(process.env.KIT_FAKE_CALLS, 'change ' + process.argv.slice(2).join(' ') + ' repo=' + repo + '\\n');
if (process.env.KIT_FAKE_MODE === 'change-fails') { process.stderr.write('boom\\n'); process.exit(1); }
const head = execFileSync('git', ['-C', repo, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
if (head !== show.result.verified_head) { process.stderr.write('not ready for review: {"code":"verification-incomplete","details":{"problems":[{"problem":"stale: the tree changed since the verification"}]}}\\n'); process.exit(1); }
process.stdout.write('# Review packet\\n');`);
process.env.MERGE_GATE_CHANGE_BIN = fakeBin('change', `exec '${process.execPath}' '${changeScript}' "$@"`);

const finding = (over = {}) => ({ id: 'f1', severity: 'blocking', question: 'docs', text: 't', obligation: 'o', evidence: 'e', consequence: 'c', ...over });
// A finished run as `workflows show RUN --view full` prints it, verified on `verified` (default the PR head). `over` replaces top-level result fields.
function kitShow({ answers, findings, dispositions = [], verified = PRHEAD, schema = 1, extraReviews = [], ...over } = {}) {
  const context = [
    { id: 'intent-1', kind: 'intent', sequence: 2, data: { goal: 'OLD GOAL', constraints: [], criteria: [] } },
    { id: 'intent-2', kind: 'intent', sequence: 3, data: { goal: 'KIT-GOAL-SENTINEL', constraints: ['KIT-CONSTRAINT'], criteria: [{ id: 'c1', statement: 'KIT-CRITERION' }] } },
    { id: 'review-0', kind: 'review', sequence: 4, data: { findings_schema: 1, intent: 'intent-1', reviewer: { name: 'stale-reviewer' }, answers: [{ question: 'use', verdict: 'fail' }], findings: [finding({ id: 'z' })] } },
    { id: 'review-1', kind: 'review', sequence: 5, data: { ...(schema === null ? {} : { findings_schema: schema }), intent: 'intent-2', reviewer: { name: 'kit-reviewer', kind: 'agent' }, answers: answers || [{ question: 'intent', verdict: 'pass', note: 'ok' }, { question: 'docs', verdict: 'pass' }], findings: findings || [] } },
    ...extraReviews,
    ...dispositions.map((d, i) => ({ id: `d${i}`, kind: 'finding-disposition', sequence: 6 + i, data: { review: 'review-1', finding: 'f1', disposition: 'fixed', reason: 'done', ...d } })),
  ];
  return { operation: 'show', status: 'completed', result: { run_id: 'run-1', workflow_id: 'change', lifecycle: 'final', current_state: 'end', completion_mode: 'completed', has_overrides: false, override_count: 0,
    initial_input: { repo: '/gone/worktree', base: BASE, review: true }, context, verified_head: verified, ...over } };
}
const setShow = (show) => fs.writeFileSync(showFile, JSON.stringify(show));
const PR = 'https://github.com/cartwmic/scratch/pull/7';
setGh({ pr: { headRefOid: PRHEAD } });
// These scenarios test the kit mapping on a repo that does not require merge-gate/passed (the gate's table check does not bind it).
// The bound-repo scenario (KitRunBoundRepo) sets gateRequired back to true.
setGh({ gateRequired: false });
const kitGate = async (show, extra = {}) => { delete process.env.KIT_FAKE_MODE; if (extra.mode) process.env.KIT_FAKE_MODE = extra.mode; if (show) setShow(show); clearMerges(); fs.writeFileSync(kitCalls, '');
  const { mode, ...rest } = extra; return (await runAsync('merge-gate', { project: '/tmp', prUrl: PR, kitRun: { id: 'run-1' }, ...rest })).result; };
const blockedDetail = () => (logRows().filter((r) => r.workflow === 'merge-gate' && r.outcome === 'blocked').pop() || {}).detail || '';
const statuses = () => ghPosts('status');
const refuses = async (what, show, want, extra = {}) => {
  const before = statuses().length;
  const out = await kitGate(show, extra);
  same([out.merged, out.outcome], [false, 'blocked: change-record'], what);
  same(mergeList(), [], `${what}: nothing merged`);
  const posted = statuses().slice(before);
  same(posted.map((x) => [x.context, x.state, x.sha]), [['merge-gate/passed', 'failure', PRHEAD]], `${what}: one failure status on the PR head`);
  if (!blockedDetail().includes(want)) fail(`${what}: the refusal does not say ${JSON.stringify(want)}: ${blockedDetail()}`);
};
const leftovers = () => fs.readdirSync(os.tmpdir()).filter((n) => n.startsWith('merge-gate-kit-'));
"""


def scenario(name, body):
    return run_harness(name, "runScenario(async () => {\n" + KIT + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n")


class KitRunAccepted(unittest.TestCase):
    def test_a_finished_run_verified_on_the_pr_head_passes_and_every_other_gate_check_still_runs(self):
        scenario("kit-accept", r"""
const out = await kitGate(kitShow(), {});
same([out.merged, out.outcome], [true, 'merged'], 'a finished kit run on the PR head merges');
same(mergeList(), ['merge'], 'merged once');
const ok = statuses().slice(-1)[0];
same([ok.context, ok.state, ok.sha], ['merge-gate/passed', 'success', PRHEAD], 'success on the PR head');
if (!ok.description.includes('kit run run-1')) fail(`the status names the kit run: ${ok.description}`);
const calls = fs.readFileSync(kitCalls, 'utf8');
if (!/^workflows show run-1 --view full$/m.test(calls)) fail(`the run was read with the kit's show: ${calls}`);
const checkout = /^change review-packet repo=(.+)$/m.exec(calls);
if (!checkout || checkout[1] === '/gone/worktree' || !checkout[1].includes('merge-gate-kit-')) fail(`the kit was given a fresh checkout of the head: ${calls}`);
same(leftovers(), [], 'the temp checkout is removed');
same(fs.existsSync(checkout[1]), false, 'the checkout is gone');
// the intent check ran on the kit run's intent (there is no intent file for a kit run)
const msg = intentCaptured('messages');
for (const w of ['KIT-GOAL-SENTINEL', 'KIT-CONSTRAINT', 'KIT-CRITERION']) if (!msg.includes(w)) fail(`agent-check intent was not given ${w}: ${msg}`);
if (msg.includes('OLD GOAL')) fail('the intent check got a superseded intent');
const comments = ghPosts('comment');
if (!comments.some((c) => /Kit run: run-1/.test(c.body || '') && /kit-reviewer: PASS/.test(c.body || ''))) fail('the summary comment does not name the kit run and its reviewer');
// the other gate checks still run: a failing check on the PR blocks a kit run too
setGh({ pr: { statusCheckRollup: [{ name: 'ci', status: 'COMPLETED', conclusion: 'FAILURE' }] } });
const red = await kitGate(kitShow());
same([red.merged, red.outcome], [false, 'blocked: 1 failing/pending check(s)'], 'a red check blocks a kit run');
setGh({ pr: { statusCheckRollup: [CLEAN_CI] } });
// a question answered fail is fine once a blocking finding on it has a disposition, `rejected` included (the kit's own rule)
const covered = await kitGate(kitShow({ answers: [{ question: 'docs', verdict: 'fail' }], findings: [finding()], dispositions: [{ disposition: 'rejected', reason: 'real: not a defect' }] }));
same([covered.merged, covered.outcome], [true, 'merged'], 'a fail answer covered by a disposed blocking finding passes');
// a note is not blocking: a finding without an obligation needs no disposition
const note = await kitGate(kitShow({ findings: [finding({ obligation: '' })] }));
same(note.merged, true, 'a demoted finding needs no disposition');
""")

    def test_the_pure_mapping_gives_the_one_record_shape_that_validateChangeRecord_checks(self):
        scenario("kit-map", r"""
const HEADX = 'a'.repeat(40);
const rec = mergeGateMod.kitRunToRecord(kitShow(), HEADX);
same(mergeGateMod.validateChangeRecord(rec, HEADX).ok, true, 'a finished run maps to a valid record');
same([rec.outcome, rec.head, rec.checkin.state, rec.reviews.map((r) => [r.name, r.verdict])], ['completed', HEADX, 'not-applicable', [['kit-reviewer', 'pass']]], 'the record shape');
for (const [what, show] of [
  ['not final', kitShow({ lifecycle: 'active' })], ['not at end', kitShow({ current_state: 'review' })], ['overridden', kitShow({ has_overrides: true, override_count: 1 })],
  ['an override count', kitShow({ override_count: 2 })], ['not completed', kitShow({ completion_mode: 'terminated' })], ['another workflow', kitShow({ workflow_id: 'other' })],
  ['no review state', kitShow({ initial_input: { repo: '/x', base: BASE, review: false } })], ['no result', { status: 'completed' }], ['not an object', null],
]) same(mergeGateMod.validateChangeRecord(mergeGateMod.kitRunToRecord(show, HEADX), HEADX).ok, false, `${what} is refused`);
const open = mergeGateMod.kitRunToRecord(kitShow({ findings: [finding()] }), HEADX);
same(open.reviews[0].verdict, 'fail', 'an undisposed blocking finding fails the review');
if (!mergeGateMod.validateChangeRecord(open, HEADX).reason.includes('open blocking finding f1')) fail('the refusal names the finding');
same(mergeGateMod.kitRunToRecord(kitShow({ findings: [finding()], dispositions: [{ reason: '  ' }] }), HEADX).reviews[0].verdict, 'fail', 'a disposition with a blank reason is not one');
same(mergeGateMod.kitRunToRecord(kitShow({ findings: [finding()], dispositions: [{ disposition: 'maybe' }] }), HEADX).reviews[0].verdict, 'fail', 'a disposition that is neither fixed nor rejected is not one');
same(mergeGateMod.kitRunToRecord(kitShow({ answers: [{ question: 'docs', verdict: 'fail' }] }), HEADX).reviews[0].verdict, 'fail', 'a fail answer with no finding fails the review');
same(mergeGateMod.kitRunToRecord(kitShow({ answers: [{ question: 'scope', verdict: 'fail' }], findings: [finding()], dispositions: [{}] }), HEADX).reviews[0].verdict, 'fail', 'a disposed finding on another question does not cover a fail answer');
// the latest disposition of a finding counts
same(mergeGateMod.kitRunToRecord(kitShow({ findings: [finding()], dispositions: [{}, { reason: '' }] }), HEADX).reviews[0].verdict, 'fail', 'a later blank disposition reopens it');
// the review is the first well-formed one for the latest intent, as the kit picks it
const bad = { id: 'review-b', kind: 'review', sequence: 4.5, data: { findings_schema: 1, intent: 'intent-2', reviewer: { name: 'bad-reviewer' }, answers: [{ question: 'x', verdict: 'fail' }], findings: [{ id: 'f9' }] } };
const own = { id: 'review-o', kind: 'review', sequence: 4.6, data: { findings_schema: 1, intent: 'intent-2', reviewer: { name: ' Kit-Author ' }, answers: [{ question: 'x', verdict: 'fail' }], findings: [] } };
const picked = kitShow({ extraReviews: [bad, own] }); picked.result.context[0].data.author = { name: 'kit-author' }; picked.result.context[1].data.author = { name: 'kit-author' };
const pk = mergeGateMod.kitRunToRecord(picked, HEADX);
same(pk.reviews.map((r) => [r.name, r.verdict]), [['kit-reviewer', 'pass']], 'a malformed review and the intent author\'s own review are skipped');
const later = kitShow({ extraReviews: [{ id: 'review-2', kind: 'review', sequence: 9, data: { findings_schema: 1, intent: 'intent-2', reviewer: { name: 'second' }, answers: [{ question: 'x', verdict: 'fail' }], findings: [] } }] });
same(mergeGateMod.kitRunToRecord(later, HEADX).reviews[0].name, 'kit-reviewer', 'the first review stands, a later one cannot replace it');
// a review with no findings_schema (the kit's v0 form): every finding counts as blocking, whatever its severity or missing fields
const v0 = (findings, dispositions = []) => mergeGateMod.kitRunToRecord(kitShow({ schema: null, findings: findings.map((f) => ({ id: f.id, text: 't' })), dispositions }), HEADX).reviews[0].verdict;
same(v0([{ id: 'f1' }]), 'fail', 'v0: a finding with no disposition is open');
same(v0([{ id: 'f1' }], [{}]), 'pass', 'v0: a finding with a disposition is settled');
same(v0([]), 'pass', 'v0: no findings passes');
same(mergeGateMod.kitRunToRecord(kitShow({ findings: [{ id: 'f1', text: 't', severity: 'note' }] }), HEADX).reviews[0].verdict, 'pass', 'with findings_schema a note needs no disposition');
// a run with no review of its latest intent
const ctx = kitShow(); ctx.result.context = ctx.result.context.filter((c) => c.kind !== 'review');
same(mergeGateMod.validateChangeRecord(mergeGateMod.kitRunToRecord(ctx, HEADX), HEADX).ok, false, 'no review of the latest intent is refused');
""")


class KitRunRefused(unittest.TestCase):
    """One case each: the gate refuses, says why, posts one failure status on the PR head, merges nothing and leaves no checkout behind."""

    def refused(self, name, show, want, extra="{}", before=""):
        scenario(name, before + f"\nawait refuses({name!r}, {show}, {want!r}, {extra});\nsame(leftovers(), [], 'no checkout is left behind');")

    def test_a_run_verified_on_another_head_is_refused(self):
        self.refused("another-head", "kitShow({ verified: OTHER })", "another tree than the PR head")

    def test_a_run_not_at_end_is_refused(self):
        self.refused("not-at-end", "kitShow({ current_state: 'review', lifecycle: 'active' })", "not final at end")

    def test_a_review_with_a_failed_answer_is_refused(self):
        self.refused("review-fail", "kitShow({ answers: [{ question: 'docs', verdict: 'fail' }] })", "reviewer(s) did not pass: kit-reviewer")

    def test_a_review_with_an_open_blocking_finding_is_refused(self):
        self.refused("open-finding", "kitShow({ findings: [finding()] })", "open blocking finding f1")

    def test_an_overridden_run_is_refused(self):
        self.refused("overridden", "kitShow({ has_overrides: true, override_count: 1 })", "overridden")

    def test_a_run_with_no_review_state_is_refused(self):
        self.refused("no-review-state", "kitShow({ initial_input: { repo: '/x', base: BASE, review: false } })", "no review")

    def test_an_answer_for_another_run_is_refused(self):
        self.refused("other-run", "kitShow({ run_id: 'run-2' })", "is not that run")

    def test_a_workflows_show_that_fails_is_refused(self):
        self.refused("show-fails", "kitShow()", "could not be read (workflows show exit 1)", "{ mode: 'fail' }")

    def test_a_workflows_show_that_prints_no_json_is_refused(self):
        self.refused("show-garbage", "kitShow()", "printed no JSON", "{ mode: 'garbage' }")

    def test_a_kit_that_refuses_on_the_head_is_refused(self):
        self.refused("kit-refuses", "kitShow()", "the kit refused the run on the PR head (exit 1)", "{ mode: 'change-fails' }")

    def test_a_pull_ref_that_cannot_be_fetched_is_refused(self):
        self.refused("no-remote", "kitShow()", "fetching the PR head failed", before="process.env.MERGE_GATE_KIT_REMOTE = path.join(tmpRoot, 'no-such-remote');")

    def test_a_pull_ref_that_is_not_the_pr_head_is_refused(self):
        self.refused("ref-moved", "kitShow()", "not the PR head", before="git(remote, 'update-ref', 'refs/pull/7/head', BASE);")

    def test_naming_both_kinds_or_neither_is_refused_before_any_kit_call(self):
        scenario("both-or-neither", r"""
const both = await kitGate(kitShow(), { changeRecord: writeRecord() });
same([both.merged, both.outcome], [false, 'blocked: change-record'], 'both a record and a run');
if (!blockedDetail().includes('name one')) fail(blockedDetail());
same(fs.readFileSync(kitCalls, 'utf8'), '', 'no kit call for an ambiguous payload');
const none = (await runAsync('merge-gate', { project: '/tmp', prUrl: PR })).result;
same([none.merged, none.outcome], [false, 'blocked: change-record'], 'neither');
same(blockedDetail(), 'change-record: no change record: the PR did not come through the change workflow', 'the refusal text is the old one');
// a good run still merges after the refusals (the gate keeps no state)
same((await kitGate(kitShow())).merged, true, 'a good run merges afterwards');
""")


class TheRecordPathIsUnchanged(unittest.TestCase):
    def test_a_t3_change_record_still_passes_and_a_failed_reviewer_is_named_as_before(self):
        scenario("kit-old-record", r"""
fs.writeFileSync(kitCalls, '');
const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: PR, changeRecord: writeRecord({ head: PRHEAD, checkin: { state: 'passed', head: PRHEAD, reason: '' } }) })).result;
same([out.merged, out.outcome], [true, 'merged'], 'a T3 change record on the PR head merges');
same(fs.readFileSync(kitCalls, 'utf8'), '', 'and no kit command ran');
const bad = mergeGateMod.validateChangeRecord({ outcome: 'completed', head: PRHEAD, reviews: [{ name: 'neon', verdict: 'fail' }], checkin: { state: 'not-applicable' } }, PRHEAD);
same(bad.reason, 'reviewer(s) did not pass: neon', 'the old refusal text is unchanged');
""")


class KitRunBoundRepo(unittest.TestCase):
    def test_a_kit_run_on_a_repo_that_requires_the_gate_is_refused_for_having_no_principles_table(self):
        # intent item 5: a kitRun proof has no reviewer table, so on a bound (shared-bar, gate-required) repo it is refused.
        scenario("kit-bound", r"""
setGh({ gateRequired: true });
const out = await kitGate(kitShow(), { prUrl: 'https://github.com/cartwmic/dotfiles/pull/7' });
same([out.merged, out.outcome], [false, 'blocked: change-record'], 'a kit run on a bound repo is refused');
same(mergeList(), [], 'nothing merged');
const detail = blockedDetail();
if (!detail.includes('principles table (') || !detail.includes('no diff reviewer review on head')) fail(`the refusal does not say the kit run has no diff reviewer table: ${detail}`);
""")


# The gate's table check runs on any change record object (plan step 2): a review-failed record and an incomplete table are refused, and the reason and the log name the rows.
class ReviewFailedRecordsNameRows(unittest.TestCase):
    def test_a_review_failed_record_with_a_fail_row_is_refused_and_names_the_row(self):
        scenario("fail-row", r"""
setGh({ gateRequired: true });
const PRD = 'https://github.com/cartwmic/dotfiles/pull/7';
const table = (over = {}) => [...Array(16)].map((_, i) => ({ section: i + 1, result: 'pass', evidence: 'README.md:1', ...(over[i + 1] || {}) }));
const diff = (principles, verdict) => ({ name: 'opus', role: 'diff', head: PRHEAD, verdict, reviewerVerdict: 'pass', text: 'VERDICT: PASS', principles });
const failed = table({ 3: { result: 'fail', evidence: 'README.md:2', obligation: 'o3', consequence: 'c3' } });
clearMerges();
const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRD, changeRecord: writeRecord({ head: PRHEAD, outcome: 'review-failed', checkin: { state: 'passed', head: PRHEAD, reason: '' }, reviews: [diff(failed, 'fail')] }) })).result;
same([out.merged, out.outcome], [false, 'blocked: change-record'], 'a review-failed record with a fail row is refused');
same(mergeList(), [], 'nothing merged');
const detail = blockedDetail();
if (!detail.includes('principle 3: o3')) fail(`the refusal does not name the fail row: ${detail}`);
const pt = logRows().filter((r) => r.action === 'principles-table').pop() || {};
same(pt.outcome, 'refused', 'the principles-table log row says refused');
if (!String(pt.detail).includes('principle 3')) fail(`the principles-table log row does not name the fail row: ${JSON.stringify(pt)}`);
""")

    def test_an_incomplete_table_on_a_completed_record_is_refused_and_names_the_missing_row(self):
        scenario("missing-row", r"""
setGh({ gateRequired: true });
const PRD = 'https://github.com/cartwmic/dotfiles/pull/7';
const table = () => [...Array(16)].map((_, i) => ({ section: i + 1, result: 'pass', evidence: 'README.md:1' }));
const incomplete = table().filter((r) => r.section !== 9);
clearMerges();
const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRD, changeRecord: writeRecord({ head: PRHEAD, checkin: { state: 'passed', head: PRHEAD, reason: '' }, reviews: [{ name: 'opus', role: 'diff', head: PRHEAD, verdict: 'pass', reviewerVerdict: 'pass', text: 'VERDICT: PASS', principles: incomplete }] }) })).result;
same([out.merged, out.outcome], [false, 'blocked: change-record'], 'an incomplete table is refused');
if (!blockedDetail().includes('missing rows for principles 9')) fail(`the refusal does not name the missing row: ${blockedDetail()}`);
""")

    def test_an_incomplete_table_on_a_review_failed_record_is_refused_and_names_the_missing_row(self):
        # The table check runs on any record object, so a review-failed record is refused with the missing row named, beside the outcome reason.
        scenario("missing-row-review-failed", r"""
setGh({ gateRequired: true });
const PRD = 'https://github.com/cartwmic/dotfiles/pull/7';
const table = () => [...Array(16)].map((_, i) => ({ section: i + 1, result: 'pass', evidence: 'README.md:1' }));
const incomplete = table().filter((r) => r.section !== 9);
clearMerges();
const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRD, changeRecord: writeRecord({ head: PRHEAD, outcome: 'review-failed', checkin: { state: 'passed', head: PRHEAD, reason: '' }, reviews: [{ name: 'opus', role: 'diff', head: PRHEAD, verdict: 'fail', reviewerVerdict: 'pass', text: 'VERDICT: PASS', principles: incomplete }] }) })).result;
same([out.merged, out.outcome], [false, 'blocked: change-record'], 'an incomplete table on a review-failed record is refused');
if (!blockedDetail().includes('missing rows for principles 9')) fail(`the refusal does not name the missing row: ${blockedDetail()}`);
""")

    def test_a_pr_that_deletes_design_principles_is_checked_against_main_sections(self):
        # The head tree has no design-principles.md, so the sections come from main alone (16), and the table passes.
        scenario("deleted-file", r"""
setGh({ gateRequired: true, pr: { headRefOid: PRHEAD, files: [{ path: 'dot_local/share/agent-harness/design-principles.md' }] } });
const PRD = 'https://github.com/cartwmic/dotfiles/pull/7';
const table = () => [...Array(16)].map((_, i) => ({ section: i + 1, result: 'pass', evidence: 'README.md:1' }));
clearMerges();
await runAsync('merge-gate', { project: '/tmp', prUrl: PRD, changeRecord: writeRecord({ head: PRHEAD, checkin: { state: 'passed', head: PRHEAD, reason: '' }, reviews: [{ name: 'opus', role: 'diff', head: PRHEAD, verdict: 'pass', reviewerVerdict: 'pass', text: 'VERDICT: PASS', principles: table() }] }) });
const pt = logRows().filter((r) => r.action === 'principles-table').pop() || {};
same(pt.outcome, 'pass', 'the table is checked against main when the PR deletes the file');
if (!String(pt.detail).startsWith('16 sections')) fail(`the check did not use main's 16 sections: ${JSON.stringify(pt)}`);
""")


if __name__ == "__main__":
    unittest.main(verbosity=2)
