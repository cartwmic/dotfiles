#!/usr/bin/env python3
"""The Plane work-item lifecycle (workflow_clients/plane-lifecycle.ts, AGENT-31): the start guard and claim, progress, rollback, the merge-gate key rules and the DEFER check.

Two layers. The library (`plane-lifecycle.ts`, which imports nothing) runs against an in-memory Plane stand-in whose calls can be interleaved, so a race is a real one. `change` and
`merge-gate` run against the same strict stand-in for the T3 runtime as the t3_workflows tests (harness_lib.py, its PRELUDE) with a stand-in `plane-item` command driven by a state file.

    python3 tests/t3-workflows/test_plane_lifecycle.py
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_lib import REPO, run_harness  # noqa: E402

DEFER_CASES = REPO / "tests/t3-workflows/defer_cases.json"

LIB = r"""
runScenario(async () => {
const lc = loadTs(path.join(repoRoot, 'dot_local/share/agent-harness/workflow_clients/plane-lifecycle.ts'), globals);
// An in-memory Plane item. Every call is async, so two runs given the same state interleave at each await, as two processes do.
const mem = (shared = null, init = {}) => {
  const st = shared || { state: 'Todo', group: 'unstarted', comments: [], clock: 0, missing: false, down: false, failComment: false, failTransition: false, calls: [], onShow: null, ...init };
  const client = {
    async show(key, opts) { await null; st.calls.push(['show', key, opts && opts.comments === false ? 'no-comments' : 'comments']); if (st.onShow) st.onShow(st, st.calls.filter((c) => c[0] === 'show').length); if (st.down) return { status: 'unreachable' }; if (st.missing) return { status: 'missing' };
      return { status: 'ok', item: { key, state: st.state, group: st.group, comments: st.comments.map((c) => ({ ...c })) } }; },
    async comment(key, text) { await null; st.calls.push(['comment', key, text]); if (st.failComment) return false; st.clock += 1; st.comments.push({ id: 'c' + String(st.clock).padStart(3, '0'), created_at: `2026-12-06T10:00:${String(st.clock).padStart(2, '0')}Z`, text }); return true; },
    async transition(key, state, group) { await null; st.calls.push(['transition', key, state, group]); if (st.failTransition) return { ok: false, detail: 'exit 1' }; st.state = state; st.group = group; return { ok: true, detail: 'moved' }; },
  };
  return { st, client };
};
const start = (client, over = {}) => lc.startRun(client, { key: 'WORK-1', runId: 'agent-31-aaaaaaaa', runName: 'agent-31', reclaim: false, runEnded: () => false, ...over });
const texts = (st) => st.comments.map((c) => c.text);
const markers = (st, event) => st.comments.filter((c) => c.text.includes(`event=${event}`)).map((c) => (/id=(\S+)/.exec(c.text) || [])[1]);
const OLD = '[plane-lifecycle] run=old id=old-bbbbbbbb event=started\nRun old-bbbbbbbb started.';
"""

TAIL = r"""
console.log(JSON.stringify(out));
});
"""


def lib(name, body, *extra):
    return run_harness(name, LIB + "const out = {};\n" + body + TAIL, extra=extra)


class StartGuard(unittest.TestCase):
    def test_an_open_item_is_claimed_and_moved_and_a_missing_closed_or_unreadable_one_is_refused_with_a_reason(self):
        lib("start-guard", r"""
{
  const { st, client } = mem();
  const r = await start(client);
  same([r.outcome, r.owns, r.reclaimed, r.markerPosted], ['ok', true, false, true], 'an open Todo item');
  same([st.state, st.group], ['In Progress', 'started'], 'moved to In Progress (group started)');
  if (!/^\[plane-lifecycle\] run=agent-31 id=agent-31-aaaaaaaa event=started/.test(st.comments[0].text)) fail(`marker: ${st.comments[0].text}`);
}
{ // already in progress (a finished run that is not merged): claimed, not owned, so a failure never drags it back to Todo
  const { st, client } = mem(null, { state: 'In Progress', group: 'started' });
  const r = await start(client);
  same([r.outcome, r.owns], ['ok', false], 'an In Progress item');
  same(st.calls.filter((c) => c[0] === 'transition'), [], 'not moved again');
}
for (const [what, init, want] of [
  ['a missing item', { missing: true }, 'missing'], ['a Done item', { state: 'Done', group: 'completed' }, 'closed'], ['a Cancelled item', { state: 'Cancelled', group: 'cancelled' }, 'closed'], ['Plane that is down', { down: true }, 'unreachable'],
]) {
  const { st, client } = mem(null, init);
  const r = await start(client);
  same([what, r.outcome, r.owns, st.comments.length, st.calls.filter((c) => c[0] === 'transition').length], [what, want, false, 0, 0], 'refused before anything is written');
}
{ const { client } = mem(); for (const bad of ['', 'WORK', 'work 1', '../x-1', 'WORK-1; rm']) same((await start(client, { key: bad })).outcome, 'invalid', `key ${JSON.stringify(bad)}`); }
""")

    def test_a_held_item_is_refused_even_for_a_run_with_the_same_name_and_the_message_says_how_to_reclaim(self):
        lib("held", r"""
const { st, client } = mem(null, { comments: [{ id: 'c000', created_at: '2026-12-06T09:00:00Z', text: OLD }], clock: 0 });
let r = await start(client);
same([r.outcome, r.holders], ['held', ['old-bbbbbbbb']], 'another run holds it');
if (!r.detail.includes('planeReclaim: true') || !r.detail.includes('old-bbbbbbbb')) fail(`the message names neither the holder nor the way out: ${r.detail}`);
same(st.comments.length, 1, 'nothing was posted');
// the same name, a different run id: still held (any unmatched started counts)
st.comments[0].text = '[plane-lifecycle] run=agent-31 id=agent-31-cccccccc event=started';
same((await start(client)).outcome, 'held', 'a second run named like the first');
// an ended marker with the same id frees it
st.comments.push({ id: 'c001', created_at: '2026-12-06T09:30:00Z', text: '[plane-lifecycle] run=agent-31 id=agent-31-cccccccc event=ended outcome=completed' });
same((await start(client)).outcome, 'ok', 'a holder that ended');
""")

    def test_a_dead_holder_is_reclaimed_automatically_or_by_force_and_every_holder_must_be_reclaimable(self):
        lib("reclaim", r"""
const two = [{ id: 'c000', created_at: '2026-12-06T09:00:00Z', text: OLD }, { id: 'c001', created_at: '2026-12-06T09:01:00Z', text: '[plane-lifecycle] run=other id=other-dddddddd event=started' }];
{ // automatic: both holders have a run-end row
  const { st, client } = mem(null, { comments: two.map((c) => ({ ...c })), clock: 1, state: 'In Progress', group: 'started' });
  const r = await start(client, { runEnded: () => true });
  same([r.outcome, r.reclaimed, r.owns, r.holders], ['ok', true, true, ['old-bbbbbbbb', 'other-dddddddd']], 'automatic reclaim of both');
  same(markers(st, 'ended'), ['old-bbbbbbbb', 'other-dddddddd'], 'an ended marker for each old holder');
  if (!texts(st).some((t) => t.includes('by=reclaim how=automatic'))) fail('the reclaim is not said');
}
{ // one holder is alive: held, nothing written
  const { st, client } = mem(null, { comments: two.map((c) => ({ ...c })), clock: 1 });
  const r = await start(client, { runEnded: (id) => id === 'old-bbbbbbbb' });
  same([r.outcome, st.comments.length], ['held', 2], 'one live holder keeps it held');
}
{ // forced
  const { st, client } = mem(null, { comments: two.map((c) => ({ ...c })), clock: 1 });
  const r = await start(client, { reclaim: true });
  same([r.outcome, r.reclaimed, r.owns], ['ok', true, true], 'forced reclaim');
  if (!texts(st).some((t) => t.includes('how=forced'))) fail('forced reclaim is not said');
}
{ // forced reclaim of an In Progress item (a cancelled run leaves it there): back to Todo with the reason, then our own move to In Progress
  const { st, client } = mem(null, { state: 'In Progress', group: 'started', comments: two.map((c) => ({ ...c })), clock: 1 });
  const r = await start(client, { reclaim: true });
  same([r.outcome, r.owns], ['ok', true], 'forced reclaim of an in-progress item');
  same(st.calls.filter((c) => c[0] === 'transition').map((c) => c[2]), ['Todo', 'In Progress'], 'Todo first, then In Progress');
  if (!texts(st).some((t) => t.includes('put this back to Todo: previous run old-bbbbbbbb') && t.includes('abandoned'))) fail('the abandoned reason is not posted');
}
{ // the Todo move failing does not stop the claim
  const { st, client } = mem(null, { state: 'In Progress', group: 'started', comments: two.map((c) => ({ ...c })), clock: 1, failTransition: true });
  const r = await start(client, { reclaim: true });
  same([r.outcome, r.owns], ['ok', true], 'a failed Todo move on forced reclaim still claims');
}
{ // Plane would not take the reclaim marker: the run does not start
  const { st, client } = mem(null, { comments: two.map((c) => ({ ...c })), clock: 1, failComment: true });
  const r = await start(client, { reclaim: true });
  same([r.outcome, r.markerPosted], ['unreachable', false], 'a reclaim that could not be written');
}
""")

    def test_two_runs_that_start_together_cannot_both_win(self):
        lib("race", r"""
const shared = mem().st;
const a = mem(shared).client, b = mem(shared).client;
const [ra, rb] = await Promise.all([start(a, { runId: 'agent-31-aaaaaaaa' }), start(b, { runId: 'agent-31-bbbbbbbb' })]);
const outcomes = [ra.outcome, rb.outcome].sort();
same(outcomes, ['held', 'ok'], 'exactly one run wins');
const loser = ra.outcome === 'held' ? ra : rb;
const winner = ra.outcome === 'ok' ? ra : rb;
same(loser.markerPosted, true, 'the loser had posted its marker');
same(markers(shared, 'ended'), [loser.runId], 'the loser ended its own marker, the winner did not');
same(shared.calls.filter((c) => c[0] === 'transition').length, 1, 'the item moved once');
same(loser.holders, [winner.runId], 'the loser names the winner');
// the earlier marker wins whichever run it is: a rival that posted first, between our post and our read-back
const one = mem(null);
one.st.onShow = (st, n) => { if (n === 2) st.comments.unshift({ id: 'c000', created_at: '2026-12-06T09:00:00Z', text: '[plane-lifecycle] run=rival id=rival-eeeeeeee event=started' }); };
const lost = await start(one.client);
same([lost.outcome, lost.holders, markers(one.st, 'ended')], ['held', ['rival-eeeeeeee'], ['agent-31-aaaaaaaa']], 'a rival earlier than us wins');
const later = mem(null);
later.st.onShow = (st, n) => { if (n === 2) st.comments.push({ id: 'c900', created_at: '2026-12-06T23:00:00Z', text: '[plane-lifecycle] run=rival id=rival-eeeeeeee event=started' }); };
same((await start(later.client)).outcome, 'ok', 'a rival later than us loses');
""")

    def test_a_failure_after_the_marker_posts_ended_so_the_next_start_is_not_locked_out(self):
        lib("partial", r"""
{ // the move fails after the marker is posted: unreachable, not owned, ended posted
  const { st, client } = mem(null, { failTransition: true });
  const r = await start(client);
  same([r.outcome, r.owns, r.markerPosted, markers(st, 'ended')], ['unreachable', false, true, ['agent-31-aaaaaaaa']], 'the move failed');
  same(st.state, 'Todo', 'the item was never moved, so there is nothing to put back');
  st.failTransition = false;
  same((await start(client, { runId: 'agent-31-ffffffff' })).outcome, 'ok', 'the next start is not held by the failed one');
}
{ // the read-back fails: ended is tried
  const { st, client } = mem();
  st.onShow = (s, n) => { if (n === 2) s.down = true; };
  const r = await start(client);
  same([r.outcome, r.markerPosted], ['unreachable', true], 'the read-back failed');
}
{ // the marker cannot be posted: unreachable, and nothing is left
  const { st, client } = mem(null, { failComment: true });
  const r = await start(client);
  same([r.outcome, r.markerPosted, st.comments.length], ['unreachable', false, 0], 'a start marker that could not be written');
}
""")


class ProgressRollbackEnd(unittest.TestCase):
    def test_progress_rollback_end_and_done_never_throw_and_rollback_only_undoes_what_the_run_did(self):
        lib("progress", r"""
{
  const { st, client } = mem();
  same(await lc.progress(client, { key: 'WORK-1', runId: 'r-aaaaaaaa', text: 'intent review published', links: [{ label: 'Intent review', url: 'https://s.example/view/1' }] }), { ok: true }, 'progress');
  same(texts(st)[0], 'Run r-aaaaaaaa: intent review published\nIntent review: https://s.example/view/1', 'a progress comment carries the run, the text and the links');
  st.failComment = true;
  same(await lc.progress(client, { key: 'WORK-1', runId: 'r-aaaaaaaa', text: 'x' }), { ok: false }, 'an outage is { ok: false }');
  same(await lc.endRun(client, { key: 'WORK-1', runId: 'r-aaaaaaaa', outcome: 'verify-failed' }), { ok: false }, 'an ended marker that could not be posted');
  const boom = { async comment() { throw new Error('boom'); }, async show() { throw new Error('boom'); }, async transition() { throw new Error('boom'); } };
  same(await lc.progress(boom, { key: 'WORK-1', runId: 'r', text: 'x' }), { ok: false }, 'a client that throws');
  same((await lc.rollback(boom, { key: 'WORK-1', runId: 'r', owns: true, reason: 'x' })).ok, false, 'a rollback through a client that throws');
  same((await lc.markDone(boom, { key: 'WORK-1' })).ok, false, 'markDone through a client that throws');
}
{
  const { st, client } = mem(null, { state: 'In Progress', group: 'started' });
  const skipped = await lc.rollback(client, { key: 'WORK-1', runId: 'r-aaaaaaaa', owns: false, reason: 'verify-failed' });
  same([skipped.ok, skipped.skipped, st.state], [true, true, 'In Progress'], 'a run that did not move the item leaves it');
  const back = await lc.rollback(client, { key: 'WORK-1', runId: 'r-aaaaaaaa', owns: true, reason: 'verify-failed: tests red' });
  same([back.ok, st.state, st.group], [true, 'Todo', 'unstarted'], 'an owned item goes back to Todo');
  same(st.calls.filter((c) => c[0] === 'transition').pop().slice(2), ['Todo', 'unstarted'], 'with the unstarted group as the fallback');
  if (!texts(st).pop().includes('verify-failed: tests red')) fail('the reason is not on the item');
  st.failTransition = true;
  const bad = await lc.rollback(client, { key: 'WORK-1', runId: 'r', owns: true, reason: 'x' });
  same([bad.ok, bad.skipped], [false, false], 'a rollback that Plane refused is reported, not hidden');
  st.failTransition = false;
  same((await lc.markDone(client, { key: 'WORK-1' })).ok, true, 'markDone');
  same([st.state, st.group], ['Done', 'completed'], 'Done by group completed');
}
""")


class KeysAndDeferrals(unittest.TestCase):
    def test_plane_lines_of_a_pr_body_are_read_like_the_pr_gate_reads_them(self):
        lib("keys", r"""
const k = (body) => lc.extractPlaneKeys(body);
same(k('Summary\n\nPlane: work-12\n'), { keys: ['WORK-12'], none: false, malformed: [] }, 'one key, case folded');
same(k('Plane: WORK-1\r\nPlane: WORK-2\nPlane: work-1\n'), { keys: ['WORK-1', 'WORK-2'], none: false, malformed: [] }, 'several keys, distinct, CRLF');
same(k('Plane: none\n'), { keys: [], none: true, malformed: [] }, 'none');
same(k('Plane: none (script pin)\n'), { keys: [], none: true, malformed: [] }, 'none with a note');
same(k('  Plane:   WORK-3  \n'), { keys: ['WORK-3'], none: false, malformed: [] }, 'indented, padded');
same(k('Plane: WORK-1 WORK-2\nPlane: TBD\nPlane:\n'), { keys: [], none: false, malformed: ['WORK-1 WORK-2', 'TBD', ''] }, 'malformed lines');
same(k('no plane line'), { keys: [], none: false, malformed: [] }, 'no line');
""")

    def test_the_defer_grammar_and_check_read_every_shared_case_as_the_python_gate_does(self):
        lib("defer-cases", r"""
const cases = JSON.parse(process.argv[6]).cases;
for (const c of cases) {
  const parsed = lc.parseDeferrals(c.text);
  same({ valid: parsed.valid.map((d) => [d.key, d.text]), invalid: parsed.invalid.map((i) => [i.line, i.reason]) }, c.parsed, `${c.name}: parse`);
  const { client } = mem();
  client.show = async (key) => { const want = c.plane[key] || 'started'; return want === 'down' ? { status: 'unreachable' } : want === 'missing' ? { status: 'missing' } : { status: 'ok', item: { key, state: 's', group: want, comments: [] } }; };
  const checked = await lc.checkDeferrals(client, c.text);
  same({ valid: checked.valid.map((d) => [d.key, d.text]), invalid: checked.invalid.map((i) => [i.line, i.reason]) }, c.checked, `${c.name}: check`);
  same(checked.unverified, c.checked.invalid.some((i) => i[1] === 'defer-unverified'), `${c.name}: unverified flag`);
}
""", DEFER_CASES.read_text())

    def test_a_plane_503_is_unverified_not_a_missing_key_and_each_key_is_read_once_without_comments(self):
        lib("defer-503", r"""
const { st, client } = mem(null, { down: true });
const r = await lc.checkDeferrals(client, 'DEFER (WORK-5): a\nDEFER (WORK-5): b\n');
same(r.invalid.map((i) => i.reason), ['defer-unverified', 'defer-unverified'], 'down is unverified');
same(r.unverified, true, 'the flag');
same(st.calls.filter((c) => c[0] === 'show'), [['show', 'WORK-5', 'no-comments']], 'one read for the key, comments left out');
st.down = false; st.missing = true;
same((await lc.checkDeferrals(client, 'DEFER (WORK-5): a\n')).invalid.map((i) => i.reason), ['defer-plane-key'], 'a missing item');
""")


class ChangeRuns(unittest.TestCase):
    """`change` end to end against the stand-in runtime and the stand-in `plane-item`."""

    def test_a_failed_run_puts_the_item_back_to_todo_with_the_reason_and_a_completed_run_leaves_it_in_progress(self):
        run_harness("change-rollback", r"""
runScenario(async () => {
const repo = newRepo();
const rows = (name, stage) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === stage);
// verify fails after the build: the item goes back to Todo with the reason, the run's marker ends, the run-end row is written
let p = changePayload(repo, { verifyCommand: 'exit 3' });
let r = await runAsync('change', p);
dropWorktree(repo, r.result);
same(r.result.outcome, 'verify-failed', 'a failing verify');
same([planeItemOf(p.planeItem).state, planeItemOf(p.planeItem).group], ['Todo', 'unstarted'], 'back to Todo');
same(planeCalls().map((c) => c.split('|')[3]), ['In Progress', 'Todo'], 'moved there and back');
let t = planeTexts(p.planeItem);
if (!t.some((x) => x.includes('put this back to Todo: verify-failed'))) fail(`no reason on the item: ${JSON.stringify(t)}`);
if (!/event=ended outcome=verify-failed/.test(t[t.length - 1])) fail(`the marker did not end last: ${JSON.stringify(t)}`);
same(rows(p.name, 'plane-rollback').map((x) => x.outcome), ['moved'], 'the rollback is logged');
same(rows(p.name, 'plane-run-end').map((x) => [x.outcome, typeof x.run_id]), [['verify-failed', 'string']], 'the run-end row');
// a completed run: the item stays In Progress, the marker ends, no rollback
fs.writeFileSync(planeCallsFile, '');
p = changePayload(repo, {});
r = await runAsync('change', p);
dropWorktree(repo, r.result);
same(r.result.outcome, 'completed', 'a run that completes');
same([planeItemOf(p.planeItem).state, rows(p.name, 'plane-rollback')], ['In Progress', []], 'left In Progress for merge-gate');
same(rows(p.name, 'plane-run-end').map((x) => x.outcome), ['completed'], 'the run-end row for a completed run');
// the item was already In Progress (an earlier run finished, not merged): a failed run does not drag it back
p = changePayload(repo, { verifyCommand: 'exit 3' });
setPlaneItem(p.planeItem, { state: 'In Progress', group: 'started' });
fs.writeFileSync(planeCallsFile, '');
r = await runAsync('change', p);
dropWorktree(repo, r.result);
same([r.result.outcome, planeItemOf(p.planeItem).state, planeCalls()], ['verify-failed', 'In Progress', []], 'an item the run did not move stays where it was');
same(rows(p.name, 'plane-rollback').map((x) => x.outcome), ['skipped'], 'logged as skipped');
// review failed (no fix round wanted: the owner stops): rolled back too
p = changePayload(repo, {});
script.reply = (name) => (name.startsWith('diff-review-neon') ? 'VERDICT: FAIL\nnope' : passReply(name));
script.answer = (n) => (n.startsWith('repair-stop-review') ? 'abort' : 'approve');
r = await runAsync('change', p);
dropWorktree(repo, r.result);
script.reply = passReply; script.answer = () => 'approve';
same(planeItemOf(p.planeItem).state, 'Todo', `a ${r.result.outcome} run is rolled back`);
console.log(JSON.stringify({ ok: true }));
});
""")

    def test_a_plane_outage_after_the_start_warns_and_the_real_outcome_stands(self):
        run_harness("change-degraded", r"""
runScenario(async () => {
const repo = newRepo();
const rows = (name, stage) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === stage);
// comments fail from the build on: the run still completes, and each lost comment is logged
let p = changePayload(repo, {});
script.reply = (name) => { if (name === 'implement') setPlaneState({ failComment: true }); return passReply(name); };
let r = await runAsync('change', p);
dropWorktree(repo, r.result);
script.reply = passReply; setPlaneState({ failComment: false });
same(r.result.outcome, 'completed', 'comments that cannot be posted do not stop the run');
if (rows(p.name, 'plane-progress').filter((x) => x.outcome === 'plane-degraded').length < 2) fail(`the lost comments are not logged: ${JSON.stringify(rows(p.name, 'plane-progress'))}`);
// the rollback fails (Plane refuses the move): the outcome is still verify-failed, and the degraded rollback is logged
p = changePayload(repo, { verifyCommand: 'exit 3' });
script.reply = (name) => { if (name === 'implement') setPlaneMode('fail'); return passReply(name); };
r = await runAsync('change', p);
dropWorktree(repo, r.result);
script.reply = passReply; setPlaneMode('ok');
same(r.result.outcome, 'verify-failed', 'the real outcome is not masked');
same(rows(p.name, 'plane-rollback').map((x) => x.outcome), ['plane-degraded'], 'the failed rollback is logged');
console.log(JSON.stringify({ ok: true }));
});
""")

    def test_progress_comments_in_the_review_loop_carry_the_loop_suffix_so_a_second_round_does_not_collide(self):
        run_harness("change-loop", r"""
runScenario(async () => {
const repo = newRepo();
let round = 0;
script.reply = (name, opts, ctx) => {
  if (name.startsWith('diff-review-neon') && !name.includes('-f')) return 'VERDICT: FAIL\nneeds more';
  // The repair step gets a real edit, committed, so the tree and HEAD move and the next review runs. Its answer marks each ref fixed, with the check that proves it.
  if (name === 'fix-review-f1') {
    // Only the prelude is loaded here (not the change helpers), so the edit and its commit are written out.
    fs.writeFileSync(path.join(ctx.worktreePath, 'duplicate.txt'), 'the duplicate check is gone\n');
    execFileSync('git', ['-C', ctx.worktreePath, 'add', '-A']);
    execFileSync('git', ['-C', ctx.worktreePath, 'commit', '-q', '-m', 'remove the duplicate check']);
    const refs = [...opts.brief.matchAll(/- (\S+) \((\S+)\):/g)].map((m) => m[1]);
    return { dispositions: refs.map((ref) => ({ ref, outcome: 'fixed', test: '', section: '', scope: '', reason: '', check: 'the duplicate check no longer runs twice' })) };
  }
  return passReply(name);
};
const p = changePayload(repo, {});
const r = await runAsync('change', p);
dropWorktree(repo, r.result);
script.reply = passReply;
same(r.result.outcome, 'completed', 'a run with one fix round');
const rounds = planeTexts(p.planeItem).filter((t) => t.includes('diff review round'));
same(rounds.length, 2, 'one comment per review round');
if (!rounds[0].includes('(fixing)') || rounds[1].includes('(fixing)')) fail(`the rounds: ${JSON.stringify(rounds)}`);
console.log(JSON.stringify({ ok: true }));
});
""")

    def test_the_start_guard_refuses_a_held_closed_or_missing_item_before_any_agent_and_reclaims_a_dead_holder(self):
        run_harness("change-guard", r"""
runScenario(async () => {
const repo = newRepo();
const rows = (name, stage) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === stage);
const HOLD = (id) => ({ id: 'c000', created_at: '2026-12-06T09:00:00Z', text: `[plane-lifecycle] run=old id=${id} event=started\nRun ${id} started.` });
for (const [what, setup, want] of [
  ['an item another run holds', (k) => setPlaneItem(k, { state: 'In Progress', group: 'started', comments: [HOLD('old-bbbbbbbb')] }), 'held'],
  ['a Done item', (k) => setPlaneItem(k, { state: 'Done', group: 'completed' }), 'closed'],
  ['a Cancelled item', (k) => setPlaneItem(k, { state: 'Cancelled', group: 'cancelled' }), 'closed'],
  ['an item Plane does not have', (k) => setPlaneState({ missing: [k] }), 'missing'],
]) {
  const p = changePayload(repo, {});
  setup(p.planeItem);
  const r = await runAsync('change', p);
  same([what, r.result.outcome, r.calls.length, r.result.worktreePath], [what, 'plane-failed', 0, ''], 'ends before any agent');
  same(rows(p.name, 'plane-guard').map((x) => x.outcome), [want], `${what}: guard row`);
  if (want === 'held') same(rows(p.name, 'plane-held').length, 1, 'the held row');
  same(planeCalls(), [], `${what}: nothing was moved`);
}
// a holder with a run-end row (it ended, but its marker did not get posted) is reclaimed on its own; a live one only by planeReclaim
let p = changePayload(repo, {});
setPlaneItem(p.planeItem, { state: 'In Progress', group: 'started', comments: [HOLD('old-bbbbbbbb')] });
fs.appendFileSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), JSON.stringify({ utc: new Date().toISOString(), workflow: 'change', run: 'old', stage: 'plane-run-end', outcome: 'verify-failed', run_id: 'old-bbbbbbbb' }) + '\n');
let r = await runAsync('change', p);
dropWorktree(repo, r.result);
same(r.result.outcome, 'completed', 'a holder with a run-end row is reclaimed');
same(rows(p.name, 'plane-reclaim').map((x) => [x.outcome, x.old_run_ids]), [['automatic', ['old-bbbbbbbb']]], 'the reclaim is logged with the old run');
p = changePayload(repo, { planeReclaim: true });
setPlaneItem(p.planeItem, { state: 'In Progress', group: 'started', comments: [HOLD('old-cccccccc')] });
r = await runAsync('change', p);
dropWorktree(repo, r.result);
same([r.result.outcome, rows(p.name, 'plane-reclaim').map((x) => x.outcome)], ['completed', ['forced']], 'planeReclaim takes a held item');
console.log(JSON.stringify({ ok: true }));
});
""")

    def test_a_deferred_finding_needs_an_open_plane_item_and_a_bad_one_turns_a_pass_into_a_fail_the_builder_sees(self):
        run_harness("change-defer", r"""
runScenario(async () => {
const repo = newRepo();
setPlaneItem('WORK-500', { state: 'Todo', group: 'unstarted' });
setPlaneItem('WORK-501', { state: 'Done', group: 'completed' });
setPlaneState({ missing: ['WORK-502'] });
const reply = (round1) => (name) => {
  if (name.startsWith('diff-review-neon') && !name.includes('-f')) return `VERDICT: PASS\n${round1}`;
  return passReply(name);
};
// a good deferral passes
let p = changePayload(repo, {});
script.reply = reply('DEFER (WORK-500): the retry can wait');
let r = await runAsync('change', p);
dropWorktree(repo, r.result);
same([r.result.outcome, r.calls.filter((c) => c.name.startsWith('fix-review')).length], ['completed', 0], 'an open item');
// a closed item, a missing item and a malformed line each turn the pass into a fail, and the builder is told why
for (const [what, line, reason] of [['a Done item', 'DEFER (WORK-501): later', 'defer-closed'], ['a missing item', 'DEFER (WORK-502): later', 'defer-plane-key'], ['a malformed key', 'DEFER (later): later', 'defer-malformed']]) {
  p = changePayload(repo, {});
  script.reply = reply(line);
  r = await runAsync('change', p);
  dropWorktree(repo, r.result);
  const fixes = r.calls.filter((c) => c.name.startsWith('fix-review'));
  if (fixes.length === 0) fail(`${what}: the bad deferral did not send the run to a fix round`);
  if (!fixes[0].opts.brief.includes(reason) || !fixes[0].opts.brief.includes('Deferral check failed')) fail(`${what}: the builder was not told ${reason}: ${fixes[0].opts.brief.slice(0, 400)}`);
  const row = logRows().find((x) => x.run === p.name && x.stage === 'review-deferrals');
  same(row && row.outcome, 'refused', `${what}: logged`);
}
// the reviewer prompt states the format
if (!r.calls.find((c) => c.name.startsWith('diff-review-opus')).opts.brief.includes('DEFER (PROJ-N): what is deferred')) fail('the reviewer prompt does not state the DEFER format');
// Plane that cannot be read is not a code problem: the run ends plane-failed, no fix round, the item goes back to Todo
p = changePayload(repo, {});
script.reply = (name) => { if (name.startsWith('diff-review-neon')) { setPlaneState({ failShow: true }); return 'VERDICT: PASS\nDEFER (WORK-500): later'; } return passReply(name); };
r = await runAsync('change', p);
dropWorktree(repo, r.result);
script.reply = passReply; setPlaneState({ failShow: false });
same(r.result.outcome, 'plane-failed', 'an unreadable Plane ends the run');
same(r.calls.filter((c) => c.name.startsWith('fix-review')).length, 0, 'the builder is not sent to fix code because Plane was down');
if (!r.result.summary.includes('could not be read')) fail(r.result.summary);
console.log(JSON.stringify({ ok: true }));
});
""")


class MergeGateKeys(unittest.TestCase):
    def test_the_key_comes_from_the_payload_the_record_or_the_pr_body_and_any_contradiction_blocks_before_the_merge(self):
        run_harness("gate-keys", r"""
runScenario(async () => {
const PR = 'https://github.com/cartwmic/scratch/pull/9';
const gate = async (body, payload = {}, rec = {}) => { clearMerges(); fs.writeFileSync(planeCallsFile, ''); setGh({ pr: { body } }); return (await runAsync('merge-gate', { project: '/tmp', projectPath: newRepo(), prUrl: PR, changeRecord: writeRecord(rec), ...payload })).result; };
const blocked = (out) => (logRows().filter((r) => r.workflow === 'merge-gate' && r.outcome === 'blocked').pop() || {}).detail || '';
// the cases that merge, and the key each moves to Done
for (const [what, body, payload, rec, key] of [
  ['record key matching the body', 'Plane: WORK-12\n', {}, {}, 'WORK-12'],
  ['payload key, no Plane line in the body', 'Summary only\n', { planeItem: 'work-7' }, { planeItem: 'WORK-7' }, 'WORK-7'],
  ['payload key matching a body with several', 'Plane: WORK-1\nPlane: WORK-7\n', { planeItem: 'WORK-7' }, { planeItem: null }, 'WORK-7'],
  ['body key only', 'Plane: work-31\n', {}, { planeItem: null }, 'WORK-31'],
]) {
  const out = await gate(body, payload, rec);
  same([what, out.outcome, mergeList()], [what, 'merged', ['merge']], 'merges');
  same(planeCalls(), [`transition|${key}|--state|Done`], `${what}: the item moved to Done`);
}
// the cases that block, each before the merge, with the gate status posted as a failure
for (const [what, body, payload, rec, why] of [
  ['payload and record disagree', 'Plane: WORK-12\n', { planeItem: 'WORK-5' }, {}, 'plane-key-mismatch'],
  ['the body names another item', 'Plane: WORK-99\n', {}, {}, 'plane-key-mismatch'],
  ['the body says none for a known item', 'Plane: none\n', {}, {}, 'plane-key-mismatch'],
  ['a malformed Plane line', 'Plane: WORK-12 WORK-13\n', {}, {}, 'plane-key-malformed'],
  ['a malformed payload key', 'Plane: WORK-12\n', { planeItem: 'not a key' }, {}, 'plane-key-malformed'],
  ['no key anywhere', 'Summary only\n', {}, { planeItem: null }, 'plane-key-missing'],
  ['none and no key', 'Plane: none\n', {}, { planeItem: null }, 'plane-key-missing'],
  ['several body keys and none named', 'Plane: WORK-1\nPlane: WORK-2\n', {}, { planeItem: null }, 'plane-key-malformed'],
]) {
  const posts = ghPosts('status').length;
  const out = await gate(body, payload, rec);
  same([what, out.merged, mergeList(), planeCalls()], [what, false, [], []], 'nothing merged, nothing moved');
  if (!blocked(out).startsWith(why)) fail(`${what}: expected ${why}, got ${blocked(out)}`);
  const status = ghPosts('status').slice(posts).pop();
  same(status && status.state, 'failure', `${what}: merge-gate/passed is a failure`);
}
console.log(JSON.stringify({ ok: true }));
});
""")

    def test_a_refusal_comments_on_the_item_and_a_merge_comments_the_pr_link_and_a_failed_comment_does_not_change_the_outcome(self):
        run_harness("gate-comments", r"""
runScenario(async () => {
const PR = 'https://github.com/cartwmic/scratch/pull/9';
const gate = async (rec = {}) => { clearMerges(); return (await runAsync('merge-gate', { project: '/tmp', projectPath: newRepo(), prUrl: PR, changeRecord: writeRecord(rec) })).result; };
setGh({ pr: { body: 'Plane: WORK-12\n' } });
same((await gate()).outcome, 'merged', 'a merge');
const t = planeTexts('WORK-12');
if (!t.some((x) => x.includes('merged; this item is Done') && x.includes(PR))) fail(`no PR-link comment: ${JSON.stringify(t)}`);
same(planeItemOf('WORK-12').state, 'Done', 'Done');
// a comment that cannot be posted after the move: still merged, logged as degraded
setPlaneItem('WORK-12', { state: 'In Progress', group: 'started', comments: [] });
setPlaneState({ failComment: true });
same((await gate()).outcome, 'merged', 'a failed PR-link comment is not a failed merge');
if (!logRows().some((r) => r.workflow === 'merge-gate' && r.action === 'plane-degraded')) fail('the lost comment is not logged');
setPlaneState({ failComment: false });
// a refusal says why on the item
setPlaneItem('WORK-12', { state: 'In Progress', group: 'started', comments: [] });
setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } });
const out = await gate();
same(out.merged, false, 'failing checks block');
setGh({ pr: { statusCheckRollup: [CLEAN_CI] } });
// a block before the key is known (payload key only) still names the item when the payload had one
setGh({ pr: { body: 'Plane: WORK-99\n' } });
const bad = await gate();
same(bad.merged, false, 'a mismatching body');
const said = planeTexts('WORK-12').filter((x) => x.includes('merge-gate refused the merge (plane-key-mismatch)'));
same(said.length, 1, 'the refusal is on the item the record names');
console.log(JSON.stringify({ ok: true }));
});
""")


if __name__ == "__main__":
    unittest.main(verbosity=2)
