#!/usr/bin/env python3
"""Black-box and runtime-contract tests for native ~/.t3/workflows/: the `merge-gate` workflow, the shartifacts step of `change`, and the crash-aware watchdog scenario.

The tests are one file of three (this one, test_t3_workflows_gate_and_watchdog.py, test_t3_workflows_stewards.py), split so the three run at the same time and each takes about
a third of the time. Each runs the workflows against the strict stand-in for the T3 runtime in harness_lib.py (its PRELUDE).

    python3 tests/t3-workflows/test_t3_workflows_gate_and_watchdog.py
"""
from __future__ import annotations

import os
import unittest

import node_worker  # noqa: E402
from harness_lib import CHANGE_COMMON, WATCHDOG, run_harness, workflow_source  # noqa: E402


GATE_COMMON = r"""
const PRX = 'https://github.com/cartwmic/scratch/pull/7';
const PRXS = 'https://github.com/cartwmic/dotfiles/pull/7';
const personalRepo = newRepo();  // origin cartwmic/scratch: the personal PR's repo
const sharedRepo = newRepo(); setBar(sharedRepo, 'shared');  // origin cartwmic/dotfiles: the shared PR's repo
const gate = async (extra = {}, rec = {}, rest = {}) => { clearMerges(); asks.length = 0; const { bar, ...ex } = extra; const url = rest.prUrl || ex.prUrl || (bar === 'shared' ? PRXS : PRX); return (await runAsync('merge-gate', { project: '/tmp', prUrl: bar === 'shared' ? PRXS : PRX, changeRecord: writeRecord(rec), projectPath: url === PRXS ? sharedRepo : personalRepo, ...ex, ...rest })).result; };
const statusPosts = () => ghPosts('status');
const lastStatus = () => statusPosts().slice(-1)[0];
const blockedWith = async (what, outcome, extra = {}, rec = {}) => {
  const before = statusPosts().length;
  const out = await gate(extra, rec);
  same([out.merged, out.outcome], [false, outcome], what);
  same(mergeList(), [], `${what}: nothing merged`);
  const posted = statusPosts().slice(before);
  same(posted.map((x) => [x.context, x.state]), [['merge-gate/passed', 'failure']], `${what}: one failure status on the one context`);
  if (posted[0].description.length > 140 || /[\n\r]/.test(posted[0].description)) fail(`${what}: status description breaks GitHub's limits: ${JSON.stringify(posted[0].description)}`);
  same(posted[0].sha, HEAD, `${what}: the status went to the PR head`);
};
"""


GATE_RECORD = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// the pure rules, one at a time
const v = (over, head = HEAD) => mergeGateMod.validateChangeRecord({ outcome: 'completed', head: HEAD, name: 'rec', triageSchema: 1, reviewRound: 1, expectedReviewers: ['opus'], reviews: [{ name: 'opus', verdict: 'pass', failed: false, invalidDeferral: false, findings: [], findingCount: 0 }], checkin: { state: 'passed', head: HEAD }, ...over }, head);
same(v({}).ok, true, 'a good record');
same(v({ usage: { stages: 3, stages_null: 1, null_reasons: { 'provider-not-claude': 1 }, cost_total_usd: 1.5 } }).ok, true, 'a record that carries the run usage total');
same(v({ outcome: 'review-failed' }).ok, false, 'outcome not completed');
same(v({ head: 'abc' }).ok, false, 'head not 40-hex');
same(v({}, 'c'.repeat(40)).ok, false, 'head is not the PR head');
same(v({ reviews: [] }).ok, false, 'no reviews');
same(v({ reviews: [{ name: 'opus', verdict: 'pass' }, { name: 'neon', verdict: 'fail' }] }).ok, false, 'one reviewer failed');
same(v({ checkin: undefined }).ok, false, 'no check-in');
same(v({ checkin: { state: 'pending', head: HEAD } }).ok, false, 'check-in neither passed nor signed off');
same(v({ checkin: { state: 'passed', head: 'e'.repeat(40) } }).ok, false, 'check-in covered another head');
same(v({ checkin: { state: 'signed-off', head: HEAD, reason: '  ' } }).ok, false, 'sign-off with no reason');
same(v({ checkin: { state: 'signed-off', head: HEAD, reason: 'owner read it' } }).ok, true, 'sign-off with a reason');
same(v({ checkin: { state: 'not-applicable', head: '' } }).ok, true, 'a run with no owner intent');
same(v({ intentOverride: { reason: '' } }).ok, false, 'override with no reason');
same(v({ closeoutOverride: { reason: ' ' } }).ok, false, 'closeout override with no reason');

// no record at all: blocked on both bars, with a failure status on the PR head
{
  const out = await runAsync('merge-gate', { project: '/tmp', projectPath: personalRepo, prUrl: PRX });
  same([out.result.merged, out.result.outcome], [false, 'blocked: change-record'], 'no changeRecord');
  same(statusPosts().map((x) => [x.context, x.state, x.sha]), [['merge-gate/passed', 'failure', HEAD]], 'no changeRecord: one failure status');
  const sh = await runAsync('merge-gate', { project: '/tmp', projectPath: sharedRepo, prUrl: PRXS });
  same([sh.result.merged, sh.result.outcome], [false, 'blocked: change-record'], 'no changeRecord on the shared bar');
  same(asks.length, 0, 'the owner is not asked to merge a PR with no record');
}
const base = `/does/not/exist-${Math.random()}.json`;
same((await gate({ changeRecord: base })).outcome, 'blocked: change-record', 'an unreadable record');
fs.writeFileSync(path.join(tmpRoot, 'junk.json'), '{not json');
same((await gate({ changeRecord: path.join(tmpRoot, 'junk.json') })).outcome, 'blocked: change-record', 'a record that is not JSON');
for (const [what, rec] of Object.entries({
  'a record of a failed run': { outcome: 'review-failed' },
  'a record for another head': { head: 'c'.repeat(40), checkin: { state: 'passed', head: 'c'.repeat(40) } },
  'an unreviewed record': { reviews: [] },
  'a record with a failing reviewer': { reviews: [{ name: 'opus', verdict: 'pass', text: '' }, { name: 'neon', verdict: 'fail', text: '' }] },
  'a signed-off check-in with no reason': { checkin: { state: 'signed-off', head: HEAD, reason: '' } },
  'a check-in for another head': { checkin: { state: 'passed', head: 'e'.repeat(40) } },
})) await blockedWith(what, 'blocked: change-record', {}, rec);

// the intent file: named and vouched, or the merge is blocked
const intentFile = path.join(tmpRoot, 'intent.md');
fs.writeFileSync(intentFile, 'the owner intent\n');
const withIntent = { intentFile, intentSha: sha256('the owner intent\n') };
await blockedWith('an intent file named but the record holds no digest', 'blocked: change-record', { intentFile }, {});
await blockedWith('an intent file that changed since the run', 'blocked: change-record', { intentFile }, { intentFile, intentSha: sha256('older text') });
await blockedWith('an intent file that is missing', 'blocked: change-record', { intentFile: path.join(tmpRoot, 'gone.md') }, { intentFile: path.join(tmpRoot, 'gone.md'), intentSha: 'f'.repeat(64) });
for (const mode of ['fail', 'lowered', 'answer']) {
  setVouch(mode);
  await blockedWith(`vouch ${mode}`, 'blocked: change-record', { intentFile }, withIntent);
}
setVouch('ok');
// the record names the file even when the caller does not: it is still checked
await blockedWith('a record with a digest but a caller with no file, and the file changed', 'blocked: change-record', {}, { intentFile, intentSha: sha256('other') });
same((await gate({ intentFile }, withIntent)).outcome, 'merged', 'a vouched, unchanged intent file passes');
same(vouchCalls().pop(), `verify ${intentFile}`, 'merge-gate asked vouch to verify the file');

// owner comments: unread blocks, a failed read blocks, a missing binary blocks
setCs('unread');
await blockedWith('unread owner comments', 'blocked: comments-unread');
for (const [mode, key] of [['bad', 'comment-sync-failed'], ['unreadable', 'comment-sync-failed']]) {
  setCs(mode);
  await blockedWith(`comment-sync ${mode}`, `blocked: ${key}`);
}
// a transient outage (exit 4) is a failure too: the gate blocks rather than passing on it
setCs('unavailable');
await blockedWith('a transient comment-sync outage', 'blocked: comment-sync-failed');
setCs('clean');
process.env.MERGE_GATE_COMMENT_SYNC_BIN = '/nonexistent/comment-sync';
await blockedWith('a missing comment-sync', 'blocked: comment-sync-failed');
process.env.MERGE_GATE_COMMENT_SYNC_BIN = csBin;
// a closeout `change` published on shartifacts: an unread owner comment on it blocks the merge even when the PR has none; unreadable blocks; clean merges
const closeoutBin = (answer) => fakeBin(`cs-closeout-${answer}`, `echo "$*" >> '${csCallsFile}'\ncase "$*" in "check --shartifact closeout77") ${answer};; esac\nexit 0`);
process.env.MERGE_GATE_COMMENT_SYNC_BIN = closeoutBin('echo "comment-sync: 1 unread comment(s) on shartifact:closeout77"; exit 1');
await blockedWith('an unread owner comment on the closeout shartifact', 'blocked: comments-unread', {}, { closeoutShartifactId: 'closeout77' });
process.env.MERGE_GATE_COMMENT_SYNC_BIN = closeoutBin('exit 3');
await blockedWith('an unreadable closeout shartifact', 'blocked: comment-sync-failed', {}, { closeoutShartifactId: 'closeout77' });
process.env.MERGE_GATE_COMMENT_SYNC_BIN = closeoutBin('exit 1');
same((await gate({}, {})).outcome, 'merged', 'a record with no closeout id does not check one');
process.env.MERGE_GATE_COMMENT_SYNC_BIN = csBin;
fs.writeFileSync(csCallsFile, '');
same((await gate({}, { closeoutShartifactId: 'closeout77' })).outcome, 'merged', 'a clean closeout shartifact merges');
if (!csCalls().includes('check --shartifact closeout77')) fail(`the closeout was not checked: ${JSON.stringify(csCalls())}`);
if (!csCalls().some((c) => c === 'check --pr cartwmic/scratch#7')) fail(`comment-sync check was not run on the PR: ${JSON.stringify(csCalls())}`);
console.log(JSON.stringify({ ok: true }));
});
"""


GATE_BAR = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
const endNotices = (url, outcome) => sends().filter((x) => x.stdin.startsWith(`[merge-gate · ${url}] ended: ${outcome}`));
const rowsOf = (url, outcome) => logRows().filter((r) => r.workflow === 'merge-gate' && r.prUrl === url && r.action === 'resolve-bar' && r.outcome === outcome);
const posts = () => ghState().posts.length;

// a personal repo: the bar is read from the PR's repo and logged, the gate merges, and the Coordinator thread is told how the run ended
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'a personal PR merges');
if (!rowsOf(PRX, 'bar-resolved').some((r) => r.repo === 'cartwmic/scratch' && r.bar === 'personal')) fail('the resolved bar is not logged');
same(endNotices(PRX, 'merged').length, 1, 'one run-end notice');
same(endNotices(PRX, 'merged')[0].args, ['thread', 'send', 'coord-thread', '-'], 'it goes to the Coordinator thread, message on stdin');
same(asks.length, 0, 'a personal PR asks nobody');

// a shared repo with a payload that says personal: the payload is ignored, the owner is asked, and the difference is logged
script.answer = () => 'hold';
same((await gate({}, {}, { bar: 'personal', prUrl: PRXS })).outcome, 'held:hold', 'the payload cannot lower the bar');
same(asks.map((a) => a.name), ['approve-merge'], 'a shared PR asks the owner');
if (!rowsOf(PRXS, 'bar-payload-differs').length) fail('a payload bar that differs from the data is not logged');
same(endNotices(PRXS, 'held:hold').length, 1, 'a hold is told to the Coordinator thread');
// the notice comes before the card: the ask-notified row precedes the ask-answered row, and the thread was sent the question
const askRows = logRows().filter((r) => r.workflow === 'merge-gate' && r.run === PRXS && r.stage === 'ask-owner').map((r) => r.outcome);
same(askRows.filter((o) => o === 'ask-notified' || o === 'ask-answered'), ['ask-notified', 'ask-answered'], 'notice, then answer');
if (!sends().some((x) => x.stdin.includes('ask "approve-merge"') && x.stdin.includes(PRXS))) fail('the ask was not told to the Coordinator thread with the PR link');
script.answer = () => 'approve';

// a payload that says shared on a personal repo cannot raise the bar either
asks.length = 0;
same((await gate({}, {}, { bar: 'shared' })).outcome, 'merged', 'a personal repo is not made shared by the payload');
same(asks.length, 0, 'no owner question');

// an unknown repo, a url that is not a github pull request, a bad bars file: nothing is posted to GitHub, nothing merges, and the end is told
const stop = async (what, outcome, url, prep = () => {}, undo = () => {}, extra = {}) => {
  resetGh(); clearMerges(); asks.length = 0;
  prep();
  const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: url, changeRecord: writeRecord(), ...extra })).result;
  undo();
  same(out, { merged: false, outcome, prUrl: url }, what);
  same(posts(), 0, `${what}: nothing was written to GitHub (no status, no comment)`);
  same(mergeList(), [], `${what}: nothing merged`);
  same(endNotices(url, outcome).length >= 1, true, `${what}: the end was told to the Coordinator thread`);
};
// a repo whose origin is another owner's: the origin check passes, and the bar is unknown for it
const unknownRepo = newRepo();
execFileSync('git', ['-C', unknownRepo, 'remote', 'set-url', 'origin', 'https://github.com/someone-else/thing.git'], { stdio: 'ignore' });
await stop('an unknown repo', 'bar-unknown', 'https://github.com/someone-else/thing/pull/3', () => {}, () => {}, { projectPath: unknownRepo });
await stop('not a pull request url', 'bar-unknown', 'https://example.com/o/r/pull/3');
const goodBars = process.env.BARS_PATH;
await stop('a missing bars file', 'config-failed', PRX, () => { process.env.BARS_PATH = '/nonexistent/bars.json'; }, () => { process.env.BARS_PATH = goodBars; }, { projectPath: personalRepo });
// a local project path must be the PR's repo
const local = newRepo();
same((await gate({}, {}, { projectPath: local })).outcome, 'merged', 'a project path that is the PR repo');
setBar(local, 'shared'); // origin is now cartwmic/dotfiles, not the PR's cartwmic/scratch
await stop('a project path of another repo', 'bar-unknown', PRX, () => {}, () => {}, { projectPath: local });

// no Coordinator thread id: the run ends `notify-thread-failed` before anything is posted to GitHub or asked, and the watchdog counts that outcome as a failure
const savedEnv = process.env.AGENT_COORDINATOR_THREAD_ID;
delete process.env.AGENT_COORDINATOR_THREAD_ID;
resetGh(); script.answer = () => 'merge'; clearMerges(); asks.length = 0;
const before = sends().length;
const noThread = (await runAsync('merge-gate', { project: '/tmp', projectPath: sharedRepo, prUrl: PRXS, changeRecord: writeRecord() })).result;
process.env.AGENT_COORDINATOR_THREAD_ID = savedEnv;
same(noThread, { merged: false, outcome: 'notify-thread-failed', prUrl: PRXS }, 'no thread id ends the run');
same([posts(), mergeList().length, asks.length, sends().length - before], [0, 0, 0, 0], 'nothing posted, merged, asked or sent');
if (!logRows().some((r) => r.workflow === 'merge-gate' && r.prUrl === PRXS && r.outcome === 'notify-thread-failed')) fail('notify-thread-failed is not logged');

// a notice that cannot be delivered never changes the outcome, and the failure is logged
resetGh(); setSendMode('fail');
same((await gate()).outcome, 'merged', 'a failed notice leaves the outcome alone');
setSendMode('ok');
if (!logRows().some((r) => r.workflow === 'merge-gate' && r.stage === 'ask-owner' && r.outcome === 'notify-failed' && r.runOutcome === 'merged')) fail('a failed run-end notice is not logged as notify-failed');
console.log(JSON.stringify({ ok: true }));
});
"""


GATE_SHARED_PATHS = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
const PRH = 'https://github.com/cartwmic/cartwmic-homelab-v2/pull/9';
const GH_URL = 'https://github.com/cartwmic/cartwmic-homelab-v2.git';
const GT_URL = 'ssh://git@gitea.internal.cartwmic.com/cartwmic/cartwmic-homelab-v2.git';
const mkHomelab = (url = GH_URL) => { const d = newRepo(); execFileSync('git', ['-C', d, 'remote', 'set-url', 'origin', url], { stdio: 'ignore' }); return d; };
const ghHomelab = mkHomelab(GH_URL);
const gtHomelab = mkHomelab(GT_URL);
const runGate = async (what, files, recOver = {}, extra = {}, ghPatch = {}) => {
  resetGh(); clearMerges(); asks.length = 0;
  setGh({ pr: { files }, ...ghPatch });
  const prUrl = extra.prUrl || PRH;
  const projectPath = extra.projectPath || ghHomelab;
  const res = (await runAsync('merge-gate', { project: '/tmp', prUrl, projectPath, changeRecord: writeRecord(recOver), ...extra })).result;
  return res;
};

// 1. Protected addition, deletion, mixed, rename-out, rename-in -> all force approve-merge even when caller claims personal.
script.answer = () => 'hold';
same((await runGate('hold protected add', [{ filename: 'scripts/media-steward/chat/cmd.py', status: 'added' }], { bar: 'shared' }, { bar: 'personal' })).outcome, 'held:hold', 'protected add held without merge');
same(asks.map((a) => a.name), ['approve-merge'], 'hold asked approve-merge');
if (!logRows().some((r) => r.workflow === 'merge-gate' && r.prUrl === PRH && r.action === 'recheck-bar' && r.outcome === 'bar-payload-differs')) fail('missing recheck-bar bar-payload-differs');

script.answer = () => 'merge';
for (const [label, files] of [
  ['addition', [{ filename: 'scripts/media-steward/chat/cmd.py', status: 'added' }]],
  ['newline in name', [{ filename: 'scripts/media-steward/chat/messages\nnew.txt', status: 'added' }]],
  ['literal backslash in name', [{ filename: 'scripts/media-steward/chat/..\\draft.py', status: 'added' }]],
  ['deletion', [{ filename: 'k8s/media-steward/bridge.py', status: 'removed' }]],
  ['mixed', [{ filename: 'k8s/other/app.yaml', status: 'modified' }, { filename: 'k8s/media-steward/primer.txt', status: 'modified' }]],
  ['rename-out', [{ filename: 'scripts/other/old.py', previous_filename: 'scripts/media-steward/chat/old.py', status: 'renamed' }]],
  ['rename-in', [{ filename: 'scripts/media-steward/chat/new.py', previous_filename: 'scripts/other/new.py', status: 'renamed' }]],
]) {
  const out = await runGate(label, files, { bar: 'shared' }, { bar: 'personal' });
  same([out.merged, out.outcome], [true, 'merged'], `${label} merges after owner approval`);
  same(asks.map((a) => a.name), ['approve-merge'], `${label} required approve-merge`);
}

// 2. Both remotes: GitHub PR with Gitea-mirror origin + multi-page --paginate --slurp API fallback.
{
  const out = await runGate(
    'gitea mirror paginated API',
    [{ filename: 'k8s/other/app.yaml', status: 'modified' }, { filename: 'k8s/media-steward/primer.txt', status: 'modified' }],
    { bar: 'shared' },
    { projectPath: gtHomelab },
    { filePageSize: 1 },
  );
  same([out.merged, out.outcome], [true, 'merged'], 'Gitea-mirror origin + paginated API merges after approve-merge');
  same(asks.map((a) => a.name), ['approve-merge'], 'Gitea-mirror origin forced approve-merge');
}

// 2b. Local git diff path (both commits exist in Gitea-mirror repo; GitHub files API fails so local git proof is required).
{
  const gitRepo = mkHomelab(GT_URL);
  const seed = path.join(gitRepo, 'scripts/media-steward/chat/a.py');
  fs.mkdirSync(path.dirname(seed), { recursive: true });
  fs.writeFileSync(seed, 'a\n');
  execFileSync('git', ['-C', gitRepo, 'add', '-A'], { stdio: 'ignore' });
  execFileSync('git', ['-C', gitRepo, 'commit', '-m', 'seed'], { stdio: 'ignore' });
  const baseSha = execFileSync('git', ['-C', gitRepo, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
  fs.mkdirSync(path.join(gitRepo, 'scripts/other'), { recursive: true });
  execFileSync('git', ['-C', gitRepo, 'mv', 'scripts/media-steward/chat/a.py', 'scripts/other/a.py'], { stdio: 'ignore' });
  execFileSync('git', ['-C', gitRepo, 'commit', '-m', 'rename out'], { stdio: 'ignore' });
  const headSha = execFileSync('git', ['-C', gitRepo, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
  resetGh(); clearMerges(); asks.length = 0;
  setGh({ failFiles: true, mergeCommit: squashCommit(baseSha), pr: { headRefOid: headSha, baseRefOid: baseSha, body: 'Plane: WORK-12\n' } });
  const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRH, projectPath: gitRepo, changeRecord: writeRecord({ head: headSha, baseSha, checkin: { state: 'passed', head: headSha, reason: '' }, bar: 'shared' }) })).result;
  same([out.merged, out.outcome], [true, 'merged'], 'local git path merges after approve-merge');
  same(asks.map((a) => a.name), ['approve-merge'], 'local git rename-out forced approve-merge');
  // Non-ancestor local commits fail closed as bar-incomplete.
  resetGh(); clearMerges(); asks.length = 0;
  setGh({ failFiles: true, mergeCommit: squashCommit(headSha), pr: { headRefOid: baseSha, baseRefOid: headSha, body: 'Plane: WORK-12\n' } });
  const badGit = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRH, projectPath: gitRepo, changeRecord: writeRecord({ head: baseSha, baseSha: headSha, checkin: { state: 'passed', head: baseSha, reason: '' }, bar: 'personal' }) })).result;
  same([badGit.merged, badGit.outcome, asks.length], [false, 'blocked: bar-incomplete', 0], 'non-ancestor local commits block bar-incomplete');
}

// 3. Routine homelab change -> stays personal, auto-merges without approve-merge.
{
  const out = await runGate('routine homelab', [{ filename: 'k8s/other/app.yaml', status: 'modified' }], { bar: 'personal' }, { bar: 'shared' });
  same([out.merged, out.outcome, asks.length], [true, 'merged', 0], 'routine homelab auto-merges with no owner ask');
}

// 4. Incomplete evidence stops automatic approval (fail closed).
for (const [label, want, patch] of [
  ['changedFiles mismatch', 'blocked: bar-incomplete', { pr: { files: [{ filename: 'k8s/other/app.yaml' }], changedFiles: 2 } }],
  ['missing status', 'blocked: bar-incomplete', { pr: { changedFiles: 1 }, prFilesRaw: '[[{"filename":"README.md"}]]' }],
  ['repeated page', 'blocked: bar-incomplete', { filePageSize: 1, pr: { files: [{ filename: 'README.md' }, { filename: 'README.md' }] } }],
  ['rename missing previous_filename', 'blocked: bar-incomplete', { pr: { files: [{ filename: 'scripts/other/x.py', status: 'renamed' }] } }],
  ['baseRefOid mismatch', 'blocked: base-moved', { pr: { files: [{ filename: 'k8s/other/app.yaml' }], baseRefOid: 'c'.repeat(40) } }],
  ['base moved mid-read', 'blocked: bar-incomplete', { moveBaseOnFiles: 'c'.repeat(40), pr: { files: [{ filename: 'k8s/other/app.yaml' }] } }],
  ['files API failure', 'blocked: bar-incomplete', { failFiles: true, pr: { files: [{ filename: 'k8s/other/app.yaml' }] } }],
  ['malformed files JSON', 'blocked: bar-incomplete', { prFilesRaw: '{bad', pr: { files: [{ filename: 'k8s/other/app.yaml' }] } }],
  ['head moved mid-read', 'blocked: head-moved', { moveHeadOnFiles: 'd'.repeat(40), pr: { files: [{ filename: 'k8s/other/app.yaml' }] } }],
]) {
  resetGh(); clearMerges(); asks.length = 0;
  setGh(patch);
  const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRH, projectPath: ghHomelab, changeRecord: writeRecord({ bar: 'personal' }) })).result;
  same([out.merged, out.outcome, asks.length], [false, want, 0], `${label}: fails closed`);
}

// 5. Stale head (new commit pushed after review) invalidates earlier decision.
{
  const out = await runGate('stale head', [{ filename: 'k8s/other/app.yaml' }], { bar: 'personal' }, {}, { pr: { headRefOid: 'd'.repeat(40), files: [{ filename: 'k8s/other/app.yaml' }] } });
  same([out.merged, out.outcome, asks.length], [false, 'blocked: change-record', 0], 'stale head blocks merge');
}

// 6. Scope escalation before merge (record.bar === "personal" and missing record.bar === undefined) -> both block scope-escalation.
for (const [label, recBar] of [['personal record', 'personal'], ['missing record.bar', undefined]]) {
  const out = await runGate(label, [{ filename: 'k8s/media-steward/primer.txt', status: 'modified' }], { bar: recBar });
  same([out.merged, out.outcome, asks.length], [false, 'blocked: scope-escalation', 0], `${label} blocks unapproved scope escalation`);
}

// 7. Already-shared repo (cartwmic/dotfiles) -> stays shared and requires approve-merge.
{
  script.answer = () => 'merge';
  const out = await runGate('dotfiles shared', [{ filename: 'README.md', status: 'modified' }], { bar: 'shared' }, { prUrl: PRXS, projectPath: sharedRepo, bar: 'personal' });
  same([out.merged, out.outcome], [true, 'merged'], 'dotfiles merges after approve-merge');
  same(asks.map((a) => a.name), ['approve-merge'], 'dotfiles asks approve-merge');
}

// 8. workflows.jsonl assertions on resolve-bar and recheck-bar rows.
{
  const rows = logRows().filter((r) => r.workflow === 'merge-gate');
  const resolved = rows.filter((r) => r.action === 'resolve-bar' && r.outcome === 'bar-resolved');
  if (!resolved.length) fail('no merge-gate resolve-bar rows');
  for (const r of resolved) {
    for (const k of ['repo', 'bar', 'base_bar', 'escalated', 'matched_paths', 'phase']) {
      if (!(k in r)) fail(`resolve-bar row missing ${k}: ${JSON.stringify(r)}`);
    }
  }
  const rechecked = rows.filter((r) => r.action === 'recheck-bar' && r.outcome === 'bar-resolved');
  if (!rechecked.length) fail('no merge-gate recheck-bar rows');
  for (const r of rechecked) {
    for (const k of ['repo', 'bar', 'base_bar', 'escalated', 'matched_paths', 'base_sha', 'head_sha', 'phase', 'outcome']) {
      if (!(k in r)) fail(`recheck-bar row missing ${k}: ${JSON.stringify(r)}`);
    }
  }
}
console.log(JSON.stringify({ ok: true }));
});
"""

GATE_STATUS = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// a pass posts exactly one status, merge-gate/passed = success, on the head the record covers, then merges; the dual-reviewer summary is a PR comment
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'a good record merges');
same(statusPosts().map((x) => [x.context, x.state, x.sha]), [['merge-gate/passed', 'success', HEAD]], 'one success status');
if (statusPosts()[0].description.length > 140) fail('the description is over 140 characters');
const comments = ghPosts('comment');
same(comments.length, 1, 'one summary comment');
for (const want of ['opus: PASS', 'neon: PASS', HEAD, 'check-in']) if (!comments[0].body.toLowerCase().includes(want.toLowerCase())) fail(`the summary lacks ${want}: ${comments[0].body}`);
same(comments[0].route, 'repos/cartwmic/scratch/issues/7/comments', 'the comment went to the PR');
same(mergeList(), ['merge'], 'merged once');
// the gate acked its own comment, so the next comment-sync check does not call it unread
if (!csCalls().includes(`ack --pr cartwmic/scratch#7 --ids issue:${comments[0].id}`)) fail(`the gate's own comment was not acked: ${JSON.stringify(csCalls())}`);
const order = (fs.readFileSync(ghCallsPath, 'utf8').trim().split('\n')).map((l) => JSON.parse(l)).filter((a) => a[0] === 'api' && a.includes('POST')).map((a) => (a.find((x) => x.startsWith('repos/')).includes('/comments') ? 'comment' : 'status'));
same(order, ['comment', 'status'], 'the summary comment comes before the pass status');

// the same SHA again after a failure: the failure status sits in the rollup and is ignored. And when the gate's ack of its own comment failed once, the next run acks it before it checks,
// so the gate's own comment is never what blocks it
resetGh(); fs.writeFileSync(csCallsFile, '');
setCs('ackfail');
const failed = await gate({}, { reviews: [] });
same(failed.merged, false, 'first run blocked');
same((await gate()).outcome, 'merged', 'a run whose own ack failed still merges (the failure is logged)');
const firstComment = ghPosts('comment')[0].id;
setCs('clean'); fs.writeFileSync(csCallsFile, '');
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'ci', status: 'COMPLETED', conclusion: 'SUCCESS' }] } });
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'the rerun on the same SHA passes: no deadlock');
same(statusPosts().map((x) => [x.context, x.state]), [['merge-gate/passed', 'failure'], ['merge-gate/passed', 'success'], ['merge-gate/passed', 'success']], 'only the one context');
const calls = csCalls();
const ackAt = calls.findIndex((c) => c.startsWith('ack --pr cartwmic/scratch#7 --ids ') && c.split('--ids ')[1].split(',').includes(`issue:${firstComment}`));
if (ackAt < 0 || ackAt > calls.indexOf('check --pr cartwmic/scratch#7')) fail(`an earlier gate comment must be acked before the check: ${JSON.stringify(calls)}`);
// a real failing check still blocks, and the gate's own failure is not what blocks
resetGh();
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'ci', status: 'COMPLETED', conclusion: 'FAILURE' }] } });
same((await gate()).outcome, 'blocked: 1 failing/pending check(s)', 'a real failing check blocks');
resetGh();

// a status or comment that cannot be posted fails closed
setGh({ failPost: true });
same((await gate()).outcome, 'blocked: status-not-posted', 'a status that cannot be posted blocks');
same(mergeList(), [], 'and nothing is merged');
resetGh(); setGh({ failComment: true });
same((await gate()).outcome, 'blocked: review-comment-failed', 'a summary comment that cannot be posted blocks');
resetGh();
// a head that moved between the pass and the merge blocks
setGh({ moveAfterPost: true });
const moved = await gate();
same([moved.merged, moved.outcome], [false, 'blocked: head-moved'], 'a push after the pass blocks the merge');
same(mergeList(), [], 'the moved head was not merged');
resetGh();
// dotfiles#1964: stale baseRefOid still matches the reviewed base while live git/ref/heads/main has moved -> ends base-moved with no merge call
setGh({ pr: { baseRefOid: 'b'.repeat(40) }, baseRef: 'f'.repeat(40) });
const baseMoved = await gate();
same([baseMoved.merged, baseMoved.outcome], [false, 'blocked: base-moved'], 'a moved live main tip blocks before merge even when pr baseRefOid is stale');
same(ghState().mergeAttempts.length, 0, 'no merge request sent when live main moved');
same(mergeList(), [], 'the stale-base PR was not merged');
same(statusPosts().slice(-1).map((x) => [x.state, x.description.startsWith('base-moved')]), [['failure', true]], 'the failure status names base-moved');
resetGh();
// a PR that is no longer open gets no status; an unreadable PR gets none either, and neither merges
setGh({ pr: { state: 'CLOSED' } });
const closed = await gate();
same([closed.merged, closed.outcome], [false, 'blocked: state=CLOSED'], 'a closed PR');
same(statusPosts().length, 0, 'no status on a closed PR');
resetGh(); setGh({ failView: true });
same((await gate()).merged, false, 'an unreadable PR blocks');
same(statusPosts().length, 0, 'no status when the head cannot be read');
resetGh();
// the shared bar still asks the owner after the checks, and a hold posts nothing and merges nothing
script.answer = () => 'hold';
same((await gate({ bar: 'shared' })).outcome, 'held:hold', 'a hold');
same(statusPosts().length, 0, 'a hold posts no status');
script.answer = () => 'merge';
same((await gate({ bar: 'shared' })).outcome, 'merged', 'the owner merges');
same(asks.map((a) => a.name), ['approve-merge'], 'the owner was asked once');
resetGh();

// the merge is one `gh api PUT .../pulls/N/merge` pinned to the head the record covers, never pullRequests.act
resetGh();
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'a clean PR merges through gh api PUT');
same(ghPosts('merge').map((x) => [x.route, x.sha, x.merge_method]), [['repos/cartwmic/scratch/pulls/7/merge', HEAD, 'squash']], 'the merge URL is built from the PR URL and pinned to the record head');
same(ghState().mergeAttempts.length, 1, 'one call when GitHub accepts it');
resetGh();
same((await gate({}, {}, { mergeMethod: 'rebase' })).outcome, 'merged', 'a rebase merge');
same(ghPosts('merge').map((x) => x.merge_method), ['rebase'], 'the merge method is passed through');
// "Base branch was modified" (another PR landed first) is retried, then the merge goes through
resetGh(); setGh({ mergeReplies: ['base', 'base'] });
same((await gate()).outcome, 'merged', 'a base that moved twice still merges');
same(ghState().mergeAttempts.map((x) => x.reply), ['base', 'base', 'ok'], 'it tried three times');
same(mergeList(), ['merge'], 'and merged once');
// a base that keeps moving ends as a block after the attempt limit, with a failure status and nothing merged
resetGh(); setGh({ mergeReplies: ['base', 'base', 'base', 'base', 'base'] });
const baseless = await gate();
same([baseless.merged, baseless.outcome], [false, 'blocked: merge-race-exhausted'], 'a base that never settles blocks with its own outcome');
same(ghState().mergeAttempts.length, 3, 'three attempts, then it stops');
same(logRows().filter((r) => r.workflow === 'merge-gate' && r.action === 'merge-retry').slice(-2).map((r) => [r.attempt, r.of]), [[1, 3], [2, 3]], 'each retry of the exhausted run is logged');
same(statusPosts().slice(-1).map((x) => [x.state, x.description.startsWith('merge-race-exhausted')]), [['failure', true]], 'the failure status names the cause');
// a replay: the PR is already MERGED on the record's head, so nothing is sent again
resetGh(); setGh({ mergedAfterPost: true });
same((await gate()).outcome, 'merged', 'a replay of merge-pr finds the PR merged on the reviewed head');
same([ghState().mergeAttempts.length, mergeList()], [0, []], 'and sends no PUT');
// the call errors but the PR was merged: read again on the right head, that is a success and nothing more is sent
resetGh(); setGh({ mergeReplies: ['error-merged'] });
same((await gate()).outcome, 'merged', 'an error followed by MERGED on the reviewed head counts as merged');
same(ghState().mergeAttempts.length, 1, 'no second PUT');
// the head moved under the pin: GitHub's own message ends the run at once, no retry
resetGh(); setGh({ mergeReplies: ['head'] });
const headless = await gate();
same([headless.merged, headless.outcome], [false, 'blocked: head-moved'], 'GitHub refused the pinned head');
same(ghState().mergeAttempts.length, 1, 'a moved head is not retried');
// any other refusal is a block and is not retried
resetGh(); setGh({ mergeReplies: ['refuse'] });
same((await gate()).outcome, 'blocked: merge-failed', 'a PR GitHub will not merge');
same(ghState().mergeAttempts.length, 1, 'an unmergeable PR is not retried');
// HTTP 200 with merged:false is not a merge, and HTTP 200 with merged:true is
resetGh(); setGh({ mergeReplies: ['false200'] });
same((await gate()).outcome, 'blocked: merge-failed', 'a 200 that says merged:false is not trusted');
same(mergeList(), [], 'and nothing was merged');
// the classifier on its own: GitHub's text, stdout and stderr both read, a merged:true 200 trusted whatever the stderr says
const okBody = JSON.stringify({ merged: true, message: 'Pull Request successfully merged' });
same(mergeGateMod.classifyMerge({ code: 0, stdout: okBody, stderr: 'warning: Base branch was modified earlier' }).kind, 'merged', 'a 200 with merged:true wins over words on stderr');
same(mergeGateMod.classifyMerge({ code: 1, stdout: '', stderr: 'gh: Base branch was modified. Review and try the merge again. (HTTP 405)' }).kind, 'base-moved', 'the message on stderr');
same(mergeGateMod.classifyMerge({ code: 1, stdout: JSON.stringify({ message: 'Base branch was modified. Review and try the merge again.' }), stderr: '' }).kind, 'base-moved', 'the message in the body on stdout');
same(mergeGateMod.classifyMerge({ code: 1, stdout: '', stderr: 'gh: Head branch was modified. Review and try the merge again. (HTTP 409)' }).kind, 'head-moved', 'a moved head');
same(mergeGateMod.classifyMerge({ code: 1, stdout: '', stderr: 'gh: Pull Request is not mergeable (HTTP 405)' }).kind, 'failed', 'any other refusal');
same(mergeGateMod.classifyMerge({ code: null, stdout: '', stderr: '' }).kind, 'failed', 'a call that could not run');
same(mergeGateMod.classifyMerge({ code: 0, stdout: 'not json', stderr: '' }).kind, 'failed', 'a 200 that is not a merge answer');
resetGh();

// forged statuses: a merge-gate/* status on the head that the gate did not post is logged as foreign; the gate's own are not
setGh({ statuses: [{ id: 999, context: 'merge-gate/passed', state: 'success', creator: { login: 'someone' } }, { id: 998, context: 'ci/other', state: 'success', creator: { login: 'x' } }] });
await gate();
await gate();
const rows = logRows().filter((r) => r.workflow === 'merge-gate');
same(rows.filter((r) => r.action === 'foreign-status').map((r) => [r.id, r.context, r.creator]), [[999, 'merge-gate/passed', 'someone'], [999, 'merge-gate/passed', 'someone']], 'only the forged status is foreign, on each run');
const ids = rows.filter((r) => r.action === 'status-posted').map((r) => r.id);
if (ids.length < 2 || new Set(ids).size !== ids.length) fail(`every status the gate posts is logged with its id: ${JSON.stringify(ids)}`);
console.log(JSON.stringify({ ok: true }));
});
"""


GATE_RETRY = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// The recorded check and job pages are from real GitHub run 50308598881.
// Supply them to the workflow, including the old failure and its successful retry.
const api = JSON.parse(fs.readFileSync(path.join(path.dirname(process.argv[3]), 'fixtures/ci-retry.json'), 'utf8'));
const [page] = api[Object.keys(api).find((route) => route.includes('/check-runs?'))];
const head = page.check_runs[0].head_sha;
const record = { head, checkin: { state: 'passed', head, reason: '' } };
const log = path.join(tmpRoot, 'retries.jsonl');
process.env.CI_RETRY_RECONCILE_LOG = log;
const verify = async () => {
  resetGh();
  const statusCheckRollup = page.check_runs.map((c) => ({ name: c.name, status: c.status, conclusion: c.conclusion, detailsUrl: c.details_url }));
  setGh({ api, pr: { headRefOid: head, statusCheckRollup } });
  script.answer = () => 'hold';
  return (await gate({ bar: 'shared' }, record)).outcome;
};
same(await verify(), 'held:hold', 'a proven retry reaches the owner');
const row = JSON.parse(fs.readFileSync(log, 'utf8'));
same([row.runId, row.failedAttempts, row.latestAttempt], [50308598881, [1], 2], 'one override');
const [jobs] = api[Object.keys(api).find((route) => route.includes('/jobs?'))];
const current = new Set(jobs.jobs.filter((j) => j.run_attempt === 2).map((j) => j.id));
page.check_runs = page.check_runs.filter((c) => current.has(c.id));
page.total_count = page.check_runs.length;
// Replay the same job URLs as a first attempt. GitHub includes advisory
// jobs in the workflow conclusion, even though the merge gate excludes them.
const run = api['repos/cartwmic/dotfiles/actions/runs/50308598881'];
const timer = page.check_runs.find((c) => c.name === 'fast-time-budget');
run.run_attempt = 1;
run.conclusion = timer.conclusion = 'failure';
same(await verify(), 'held:hold', 'advisory failure alone cannot block a first attempt');
run.status = timer.status = 'in_progress';
run.conclusion = timer.conclusion = null;
same(await verify(), 'held:hold', 'pending advisory alone cannot block a first attempt');
run.run_attempt = 2;
same(await verify(), 'blocked: workflow-run-not-clean:50308598881', 'an incomplete retry still blocks');
run.status = timer.status = 'completed';
run.conclusion = 'success';
timer.conclusion = 'skipped';
for (const c of page.check_runs) delete c.id;
same(await verify(), 'blocked: check-run-missing-id', 'a green summary without check IDs blocks');
same(asks.length, 0, 'no owner gate on missing evidence');
same(mergeList(), [], 'missing evidence never merges');
same(JSON.parse(fs.readFileSync(log, 'utf8')), row, 'no override on refusal');
console.log(JSON.stringify({ ok: true }));
});
"""



GATE_WAIT = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// the gate waits for the PR's other checks itself: pending checks are waited for, then the merge goes ahead
setGh({ pr: { statusCheckRollup: [{ status: 'IN_PROGRESS', name: 'ci' }] } });
process.env.MERGE_GATE_WAIT_MS = '5000';
setTimeout(() => setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'SUCCESS', name: 'ci' }] } }), 150);
const t0 = Date.now();
same((await gate()).outcome, 'merged', 'merged once the pending check finished');
if (Date.now() - t0 < 100) fail('the gate did not wait for the pending check');
// an empty list is not "no checks" right after a push: it counts as pending for the settle window; still empty after it, the gate fails closed and merges nothing
resetGh();
setGh({ pr: { statusCheckRollup: [] } });
process.env.MERGE_GATE_SETTLE_MS = '300';
const t1 = Date.now();
same((await gate()).outcome, 'blocked: no-checks', 'an empty check list blocks after the settle window');
if (Date.now() - t1 < 250) fail(`an empty check list was judged at once (${Date.now() - t1}ms): CI may not have registered yet`);
same(mergeList(), [], 'a PR with no checks is never merged');
same(ghPosts('status').slice(-1).map((x) => [x.state, x.description.startsWith('no-checks')]), [['failure', true]], 'the block posts a failure status that names no-checks');
// only the gate's own status on the head is the same as no check at all
resetGh();
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'SUCCESS' }] } });
same((await gate()).outcome, 'blocked: no-checks', 'the gate\'s own status is not a check');
// a rollup gh did not give as a list is a failed read, not a pass
resetGh();
setGh({ pr: { statusCheckRollup: null } });
same((await gate()).outcome, 'blocked: check list unreadable 3 times', 'an unreadable check list blocks');
same(mergeList(), [], 'an unreadable check list is never merged');
// checks that show up during the settle window are judged: here one fails
resetGh();
setGh({ pr: { statusCheckRollup: [] } });
setTimeout(() => setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } }), 100);
same((await gate()).outcome, 'blocked: 1 failing/pending check(s)', 'a check that appeared in the settle window and failed');
// an advisory check (reached-lines has no `needs:`, so it can register before `fast`) does not end the settle window: the gate keeps waiting for the required checks, then merges
// (successive reads come from a queue, so there is no clock wait; the 5 s window is never reached)
process.env.MERGE_GATE_SETTLE_MS = '5000';
resetGh();
const advisoryOnly = [{ status: 'IN_PROGRESS', name: 'reached-lines' }];
setGh({ rollupQueue: [advisoryOnly, advisoryOnly, [...advisoryOnly, { status: 'COMPLETED', conclusion: 'SUCCESS', name: 'fast' }]] });
same((await gate()).outcome, 'merged', 'an advisory check alone does not end the settle window early');
same(mergeList(), ['merge'], 'the PR merged once, after fast reported');
process.env.MERGE_GATE_SETTLE_MS = '0';
// the gate's own status never counts as pending, so a first run, where branch protection waits on merge-gate/passed, is not stuck
resetGh();
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'PENDING' }, { name: 'ci', status: 'COMPLETED', conclusion: 'SUCCESS' }] } });
same((await gate()).outcome, 'merged', 'the gate ignores its own pending status');
// a check that never finishes times out with no status and no merge
resetGh();
process.env.MERGE_GATE_WAIT_MS = '120';
setGh({ pr: { statusCheckRollup: [{ status: 'IN_PROGRESS', name: 'ci' }] } });
const timed = await gate();
same([timed.merged, timed.outcome], [false, 'blocked: checks timed out'], 'a check that never finishes');
same(statusPosts().length, 0, 'a timeout posts no status');
// gh that keeps failing is an error, not a hang
resetGh(); setGh({ failView: true });
process.env.MERGE_GATE_WAIT_MS = '60000';  // the 120 ms window of the case above would end before the third failure on a slow machine, and read as a timeout
same((await gate()).outcome, 'blocked: gh pr view failed 3 times', 'gh down');
console.log(JSON.stringify({ ok: true }));
});
"""


SHARTIFACTS = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const callsFile = path.join(tmpRoot, 'shartifact-calls.log');
const calls = () => (fs.existsSync(callsFile) ? fs.readFileSync(callsFile, 'utf8').trim().split('\n').filter(Boolean) : []);
const URL_OK = 'https://shartifacts.example.com/view/abc123';
const pubBin = (name, body) => fakeBin(name, `echo "$*" >> '${callsFile}'\n${body}`);
const okBin = () => pubBin('sp-ok', `echo abc123\necho "${URL_OK}"`);
const artRow = (name) => logRows().find((x) => x.run === name && x.stage === 'plan-artifact');
const rowOf = (name, stage) => logRows().find((x) => x.run === name && x.stage === stage);
const INTENT_TEXT = 'SHARTIFACTS-INTENT-SENTINEL';
const sharedRun = async (extra = {}) => { reset(); fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, ''); fs.writeFileSync(csWatchDirsFile, ''); const p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared', ...extra }); const r = await done(p); return { p, r }; };

// success: the review is published as a DRAFT, watched, linked in both prompts, checked in comment-sync-final, and its id is in the log row and the change record
process.env.CHANGE_SHARTIFACT_BIN = okBin();
let { p, r } = await sharedRun();
same(r.result.outcome, 'completed', 'a run with a published intent review');
same(calls(), [`--title Intent review: ${p.name} --draft ${artifactOf(p.name)}`], 'shartifact-publish arguments: a draft, never --sign-off');
same(csCalls(), ['watch --shartifact abc123', 'check --shartifact abc123'], 'the review is watched and checked before the record (no start check: it did not exist yet)');
same(csWatchDirs(), [fs.realpathSync(repo)], 'the watch is registered from the repo, not from the daemon\'s own folder (comment-sync keys it by the working folder)');
if (!fs.readFileSync(artifactOf(p.name), 'utf8').includes('# Intent review')) fail('the local artifact is still written');
let row = artRow(p.name);
if (row.url !== URL_OK || row.publish !== 'published' || row.shartifact !== 'abc123' || row.watch !== 'watching' || row.path !== artifactOf(p.name) || typeof row.duration_ms !== 'number') fail(`the log row: ${JSON.stringify(row)}`);
same(asks.map((a) => a.name), ['approve-plan'], 'the approval question');
if (!asks[0].opts.title.includes(URL_OK) || !asks[0].opts.title.includes(artifactOf(p.name))) fail(`the approval names the artifact and the local copy: ${asks[0].opts.title}`);
same(asks[0].opts.links, [{ label: 'Intent review', url: URL_OK }], 'the approval links the artifact');
same([recordOf(r.result).intentShartifactId, recordOf(r.result).closeoutShartifactId], ['abc123', ''], 'the change record holds the intent id and no closeout id');
// an unread comment on the published review stops the run before the record
reset(); fs.writeFileSync(csCallsFile, '');
scripted({ implement: () => { setCs('unread'); return 'built'; } });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'comments-unread', 'an owner comment on the published review');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written with an unread comment on the review');
// a caller commentSync.shartifact and the published id are both checked, the caller's first and never overwritten
({ p, r } = await sharedRun({ commentSync: { shartifact: 'caller9' } }));
same(r.result.outcome, 'completed', 'caller target plus published review');
same(csCalls(), ['check --shartifact caller9', 'watch --shartifact abc123', 'check --shartifact caller9', 'check --shartifact abc123'], 'both ids are checked');
// the blocker question carries the link too
reset(); fs.rmSync(callsFile, { force: true });
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a blocked plan');
if (!asks[0].opts.title.includes(URL_OK)) fail(`the blocker question names the artifact: ${asks[0].opts.title}`);
same(asks[0].opts.links, [{ label: 'Intent review', url: URL_OK }], 'the blocker question links the artifact');

// every failure falls back to the local file path, never fails the run, and is logged `publish: failed:<reason>` (the owner's failed-publish measure counts these)
const fallbacks = {
  'a missing binary': ['/nonexistent/shartifact-publish', 'no-binary'],
  'a non-zero exit': [pubBin('sp-exit3', 'echo boom >&2\nexit 3'), 'exit-3'],
  'an empty answer': [pubBin('sp-empty', 'exit 0'), 'no-id'],
  'an id with a bad character': [pubBin('sp-badid', 'echo "bad id!"\necho "https://x/view/1"'), 'no-id'],
  'a line that is not a URL': [pubBin('sp-text', 'echo abc123\necho "saved, see the app"'), 'bad-url'],
  'a URL that is not http or https': [pubBin('sp-file', 'echo abc123\necho "file:///etc/passwd"'), 'bad-url'],
};
for (const [what, [bin, status]] of Object.entries(fallbacks)) {
  process.env.CHANGE_SHARTIFACT_BIN = bin;
  ({ p, r } = await sharedRun());
  same(r.result.outcome, 'completed', `${what} never fails the run`);
  row = artRow(p.name);
  if (row.outcome !== 'written' || row.publish !== `failed:${status}` || 'url' in row || 'shartifact' in row || row.path !== artifactOf(p.name)) fail(`${what}: log row ${JSON.stringify(row)}`);
  if (!asks[0].opts.title.includes(artifactOf(p.name)) || asks[0].opts.title.includes('http') || 'links' in asks[0].opts) fail(`${what}: the approval falls back to the local path: ${JSON.stringify(asks[0].opts)}`);
  same(csCalls(), [], `${what}: nothing to watch or check`);
}

// a binary that hangs is killed at CHANGE_SHARTIFACT_TIMEOUT_MS
process.env.CHANGE_SHARTIFACT_BIN = pubBin('sp-hang', 'exec sleep 20');
process.env.CHANGE_SHARTIFACT_TIMEOUT_MS = '300';
const t0 = Date.now();
({ p, r } = await sharedRun());
const took = Date.now() - t0;
delete process.env.CHANGE_SHARTIFACT_TIMEOUT_MS;
same(r.result.outcome, 'completed', 'a hung shartifact-publish never fails the run');
if (took > 10000) fail(`the publish was not cut at the timeout: ${took} ms`);
row = artRow(p.name);
if (row.publish !== 'failed:timeout-or-start-failed' || 'url' in row || row.duration_ms < 250) fail(`timeout: log row ${JSON.stringify(row)}`);

// --- Lock 3: closeoutFile ---
const closeout = path.join(tmpRoot, 'closeout.md');
fs.writeFileSync(closeout, '# Closeout\nall done\n');
const closeRun = async (extra = {}, payloadExtra = {}) => { reset(); fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, ''); fs.writeFileSync(csWatchDirsFile, ''); fs.writeFileSync(vouchCallsFile, ''); const p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: closeout, ...payloadExtra }); const r = await done(p); return { p, r }; };
const pubSignOff = () => pubBin('sp-so', `case "$*" in *--sign-off*) echo closeout77\necho "https://shartifacts.example.com/view/closeout77";; *) echo review88\necho "https://shartifacts.example.com/view/review88";; esac`);
// a vouched closeout publishes with --sign-off, is watched, checked in comment-sync-final with the intent review, and recorded
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
({ p, r } = await closeRun());
same(r.result.outcome, 'completed', 'a vouched closeout');
same(calls(), [`--title Intent review: ${p.name} --draft ${artifactOf(p.name)}`, `--title Closeout: ${p.name} --sign-off ${closeout}`], 'the review is a draft and the closeout a sign-off');
same(csCalls(), ['watch --shartifact review88', 'watch --shartifact closeout77', 'watch --shartifact closeout77', 'check --shartifact review88', 'check --shartifact closeout77'], 'both published ids are watched (the closeout from the repo and from the run\'s worktree) and checked in comment-sync-final');
if (!csWatchDirs().every((d) => d.length > 0 && d !== fs.realpathSync(process.cwd())) || csWatchDirs()[0] !== fs.realpathSync(repo)) fail(`watches are registered from the repo/worktree, never the daemon folder: ${csWatchDirs()}`);
if (!vouchCalls().includes(`verify ${closeout}`)) fail(`the closeout is verified by vouch: ${vouchCalls()}`);
let rec = recordOf(r.result);
same([rec.closeoutFile, rec.closeoutShartifactId, rec.intentShartifactId], [closeout, 'closeout77', 'review88'], 'the change record');
row = rowOf(p.name, 'closeout-publish');
if (row.outcome !== 'published' || row.shartifact !== 'closeout77') fail(`closeout-publish row: ${JSON.stringify(row)}`);
// the order: the vouch recheck of the intent comes first, then the closeout publish, then the final comment gate
const stages = logRows().filter((x) => x.run === p.name).map((x) => x.stage);
if (!(stages.indexOf('closeout-publish') > stages.indexOf('plan-artifact') && stages.indexOf('closeout-publish') < stages.indexOf('change-record'))) fail(`stage order: ${stages}`);
// a closeout that does not pass vouch at sign-off ends the run `vouch-failed`, publishes nothing, writes no record
for (const mode of ['fail', 'lowered', 'answer']) {
  const onlyCloseout = mode;
  process.env.CHANGE_VOUCH_BIN = fakeBin(`vouch-${mode}`, `echo "$*" | sed 's/ --json//' >> '${vouchCallsFile}'\nfile=""; json=""; for a in "$@"; do file="$a"; [ "$a" = --json ] && json=1; done\ncase "$file" in ${closeout}) m='${onlyCloseout}';; *) m=ok;; esac\nif [ -n "$json" ]; then case "$m" in ok) printf '{"file":"%s","state":"passed","level":"sign-off","failed":[],"lacking":[],"sign_off":true}\\n' "$file"; exit 0;; lowered) printf '{"file":"%s","state":"lowered","level":"read-only","failed":[],"lacking":[],"sign_off":false}\\n' "$file"; exit 0;; answer) printf '{"file":"%s","state":"passed","level":"answer","failed":[],"lacking":[],"sign_off":false}\\n' "$file"; exit 0;; *) printf '{"file":"%s","state":"failed","level":"sign-off","failed":[],"lacking":[],"sign_off":false}\\n' "$file"; exit 1;; esac; fi\ncase "$m" in fail) echo "vouch: not passed" >&2; exit 1;; lowered) echo "$file: let out at a lowered level read-only (from sign-off) by x: y"; exit 0;; answer) echo "$file: passed at level answer"; exit 0;; *) echo "$file: passed at level sign-off"; exit 0;; esac`);
  ({ p, r } = await closeRun());
  same(r.result.outcome, 'vouch-failed', `a closeout whose vouch is ${mode}`);
  if (calls().some((c) => c.includes('--sign-off'))) fail(`${mode}: an unvouched closeout reached the publisher`);
  if (fs.existsSync(recordFileFor(p.name))) fail(`${mode}: a record was written`);
  same(rowOf(p.name, 'closeout-review').outcome, 'vouch-failed', `${mode}: logged`);
  same(r.calls.filter((c) => c.name.startsWith('closeout-review')).length, 0, `${mode}: an unvouched closeout is refused before any reviewer is spent`);
}
process.env.CHANGE_VOUCH_BIN = vouchBinFake;
// a failed closeout publish ends the run, with no draft fallback and no record
process.env.CHANGE_SHARTIFACT_BIN = pubBin('sp-so-fail', `case "$*" in *--sign-off*) echo refused >&2; exit 2;; *) echo review88\necho "https://shartifacts.example.com/view/review88";; esac`);
({ p, r } = await closeRun());
same(r.result.outcome, 'shartifact-publish-failed', 'a closeout publish that fails');
if (calls().some((c) => c.includes('--draft') && c.includes('Closeout'))) fail('a failed sign-off publish fell back to a draft');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written after a failed closeout publish');
same(rowOf(p.name, 'closeout-publish').outcome, 'failed:exit-2', 'logged with the reason');
// a missing publisher binary is the same failure
process.env.CHANGE_SHARTIFACT_BIN = '/nonexistent/shartifact-publish';
({ p, r } = await closeRun());
same(r.result.outcome, 'shartifact-publish-failed', 'a closeout with no publisher binary');
// an unread owner comment on the closeout stops the run before the record
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
reset();
fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, '');
process.env.CHANGE_COMMENT_SYNC_BIN = fakeBin('cs-closeout-unread', `echo "$*" >> '${csCallsFile}'\ncase "$*" in "check --shartifact closeout77") echo "comment-sync: 1 unread"; exit 1;; esac\nexit 0`);
p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: closeout });
r = await done(p);
process.env.CHANGE_COMMENT_SYNC_BIN = csBin;
same(r.result.outcome, 'comments-unread', 'an owner comment on the closeout');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written with an unread comment on the closeout');
// `~/` is expanded before vouch sees the path
reset(); fs.writeFileSync(vouchCallsFile, '');
const homeRel = path.join(os.homedir(), `.t3-closeout-test-${process.pid}.md`);
fs.writeFileSync(homeRel, '# Closeout\n');
try {
  p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: `~/${path.basename(homeRel)}` });
  r = await done(p);
  same(r.result.outcome, 'completed', 'a ~/ closeout path');
  if (!vouchCalls().includes(`verify ${homeRel}`)) fail(`vouch saw an unexpanded path: ${vouchCalls()}`);
} finally { fs.rmSync(homeRel, { force: true }); }
// a relative closeout path is resolved against the repo, not the daemon's folder
reset(); fs.writeFileSync(vouchCallsFile, '');
fs.writeFileSync(path.join(repo, 'rel-closeout.md'), '# Closeout\n');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: 'rel-closeout.md' });
r = await done(p);
same(r.result.outcome, 'completed', 'a relative closeout path');
if (!vouchCalls().includes(`verify ${path.join(repo, 'rel-closeout.md')}`)) fail(`vouch saw a path not resolved against the repo: ${vouchCalls()}`);
// the closeout review: every reviewer reads the vouched closeout against the principles, the Owner Intent and the Bar; a fail goes to the owner and never to a builder
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
const closeoutReviewRun = async (answer, neonReply) => {
  reset(); fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, '');
  script.reply = (name) => (name === 'closeout-review-neon' ? neonReply : passReply(name));
  script.answer = (n) => (n === 'closeout-review-failed' ? answer : 'approve');
  const q = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: closeout });
  return { q, res: await done(q) };
};
let cro = await closeoutReviewRun('continue', 'VERDICT: PASS');
same(cro.res.result.outcome, 'completed', 'a closeout both reviewers pass');
same(cro.res.calls.filter((c) => c.name.startsWith('closeout-review')).map((c) => [c.name, c.opts.interactionMode]), [['closeout-review-opus', 'plan'], ['closeout-review-neon', 'plan']], 'every reviewer reads the closeout, read-only');
for (const c of cro.res.calls.filter((x) => x.name.startsWith('closeout-review'))) for (const want of ['design-principles.md', INTENT_TEXT, 'Bar: cartwmic/scratch = personal', '# Closeout']) if (!c.opts.brief.includes(want)) fail(`${c.name} brief lacks ${want}`);
same(asks.map((a) => a.name), [], 'no question when the closeout passes');
if (!logRows().some((x) => x.run === cro.q.name && x.stage === 'closeout-review' && x.outcome === 'passed' && typeof x.duration_ms === 'number')) fail('the closeout-review stage logs its duration_ms');
// a reviewer that fails it: the owner is asked, and an abort ends the run before anything is published; no builder is ever called for a closeout
cro = await closeoutReviewRun('abort', 'VERDICT: FAIL\nthe closeout says more than the diff did');
same(cro.res.result.outcome, 'closeout-failed', 'a failed closeout review and the owner aborts');
same(asks.map((a) => a.name), ['closeout-review-failed'], 'the owner is asked once');
if (cro.res.calls.some((c) => /^(fix-|implement)/.test(c.name) && c.name !== 'implement')) fail('a closeout failure started a builder');
if (calls().some((c) => c.includes('--sign-off'))) fail('a closeout that failed review was published');
if (fs.existsSync(recordFileFor(cro.q.name))) fail('a record was written after an aborted closeout review');
// a reviewer with no usable reply is a failed review too
cro = await closeoutReviewRun('abort', 'looks fine to me');
same(cro.res.result.outcome, 'closeout-failed', 'a closeout reviewer that gives no structured reply');
if (!logRows().some((x) => x.run === cro.q.name && x.stage === 'reviewer-failed' && x.agent === 'closeout-review-neon')) fail('a reviewer that failed to reply is logged reviewer-failed');
// the stage limit: shown to the reviewers (checked on every call), carried by the stage row and by the failed-reviewer row
expectLimitsSeen(['closeoutReview'], 'closeout');
limitRows('closeout-review', 900000, 'closeout');
limitRows('reviewer-failed', 900000, 'closeout');
// the owner continues with a reason: published, the reason is in the log and the record
cro = await closeoutReviewRun('continue', 'VERDICT: FAIL\nminor wording');
same(cro.res.result.outcome, 'completed', 'the owner continues past a failed closeout review');
if (!calls().some((c) => c.includes('--sign-off'))) fail('the closeout was not published after the owner continued');
const ovRow = logRows().find((x) => x.run === cro.q.name && x.stage === 'closeout-review' && x.outcome === 'override');
if (!ovRow || ovRow.reason !== 'a stated reason') fail(`the override row: ${JSON.stringify(ovRow)}`);
same(recordOf(cro.res.result).closeoutOverride.reason, 'a stated reason', 'the change record holds the closeout override');

// --- agent-report: unattended agents report problems into one log; the run shows the count and lines ---
const reportLog = path.join(tmpRoot, 'agent-reports.jsonl');
process.env.AGENT_HARNESS_REPORT_LOG = reportLog;
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
const reportRow = (run, stage, seat, message) => JSON.stringify({ ts: '2026-12-08T10:00:00Z', run, stage, seat, message, session: null });
const seedReports = (name, extra = []) => fs.writeFileSync(reportLog, [reportRow(name, 'implement', 'builder', 'tool x failed'), reportRow('other-run', 'implement', 'builder', 'not mine'), reportRow(name, 'fix-review-f2', 'builder', 'limit too tight'), ...extra].join('\n') + '\n');
const closeoutPromptOf = (res) => res.calls.find((c) => c.name === 'closeout-review-opus').opts.brief;
// the report flow: the builder brief names the run and stage; the record and the closeout prompt carry this run's lines only
seedReports('rep-flow');
({ p, r } = await closeRun({}, { name: 'rep-flow' }));
same(r.result.outcome, 'completed', 'a run with reports completes');
const implBrief = r.calls.find((c) => c.name === 'implement').opts.brief;
if (!implBrief.includes(`agent-report 'rep-flow' 'implement' builder "one line"`) || !implBrief.includes('do not stop or ask')) fail(`the implement brief lacks the report line: ${implBrief}`);
rec = recordOf(r.result);
same([rec.agentReports.count, rec.agentReports.lines.map((l) => l.message)], [2, ['tool x failed', 'limit too tight']], 'the record holds this run\'s lines and not the other run\'s');
same(rec.agentReports.lines[0], { ts: '2026-12-08T10:00:00Z', stage: 'implement', seat: 'builder', message: 'tool x failed' }, 'a line keeps ts, stage, seat and message');
const prompt = closeoutPromptOf(r);
for (const want of ['Agent reports for this run: 2', 'implement builder: tool x failed', 'fix-review-f2 builder: limit too tight', 'never a ground to fail the closeout']) if (!prompt.includes(want)) fail(`the closeout prompt lacks ${want}: ${prompt}`);
if (prompt.includes('not mine')) fail('the other run\'s line reached the closeout prompt');
same(logRows().find((x) => x.run === p.name && x.stage === 'change-record' && x.outcome === 'written').reports, 2, 'the change-record row counts the reports');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts a record with agentReports');
const bare = { ...rec }; delete bare.agentReports;
same(mergeGateMod.validateChangeRecord(bare, rec.head).ok, true, 'merge-gate accepts a record without agentReports');
// no log: count 0, the run completes
fs.rmSync(reportLog, { force: true });
({ p, r } = await closeRun({}, { name: 'rep-empty' }));
same([r.result.outcome, recordOf(r.result).agentReports], ['completed', { count: 0, lines: [] }], 'no log: zero reports');
if (!closeoutPromptOf(r).includes('Agent reports for this run: 0')) fail('the closeout prompt shows a zero count');
// a partial line (no ts, a numeric message, not JSON) cannot fail the step's decoder
seedReports('rep-coerce', ['{"run":"rep-coerce","stage":"s","seat":"builder","message":5}', 'not json at all', '{"run":"rep-coerce"}']);
({ p, r } = await closeRun({}, { name: 'rep-coerce' }));
same(r.result.outcome, 'completed', 'partial report lines do not fail the run');
same(recordOf(r.result).agentReports.lines.slice(2), [{ ts: '', stage: 's', seat: 'builder', message: '5' }, { ts: '', stage: '', seat: '', message: '' }], 'missing fields become empty strings, a number becomes its text');
// a run name with a quote is escaped in the brief
seedReports("it's");
({ p, r } = await closeRun({}, { name: "it's" }));
if (!r.calls.find((c) => c.name === 'implement').opts.brief.includes(`agent-report 'it'\\''s' 'implement' builder`)) fail('a quote in the run name is escaped for the shell');

// replay 1: a resumed run re-reads the JOURNALED lines. write-change-record is taken out of the replay journal so it runs live (a replayed step returns without running), and the record file is removed first.
seedReports('rep-replay');
({ p, r } = await closeRun({}, { name: 'rep-replay' }));
same(r.result.outcome, 'completed', 'replay: the first run');
const journal1 = JSON.parse(JSON.stringify(script.journal));
const outcomes1 = JSON.parse(JSON.stringify(script.agentOutcomes));
same(journal1['agent-reports-read'].count, 2, 'replay: the step journals the count');
fs.rmSync(recordFileFor('rep-replay'), { force: true });
fs.writeFileSync(reportLog, [1, 2, 3, 4, 5].map((n) => reportRow('rep-replay', 'later', 'builder', `later ${n}`)).join('\n') + '\n');
delete journal1['write-change-record'];
const sn0 = stepNames.length;
script.replayJournal = journal1;
script.agentReplay = outcomes1;
let again;
try { again = await runAsync('change', p, r.runId); } finally { script.replayJournal = null; script.agentReplay = null; }
// the first run's worktree was already dropped by closeRun, and the replay reuses its journaled path
const ran = stepNames.slice(sn0);
if (!ran.includes('write-change-record') || ran.includes('agent-reports-read')) fail(`replay: write-change-record must run live and agent-reports-read must be replayed: ${ran}`);
const rec2 = JSON.parse(fs.readFileSync(recordFileFor('rep-replay'), 'utf8'));
same([rec2.agentReports.count, rec2.agentReports.lines.map((l) => l.message)], [2, ['tool x failed', 'limit too tight']], 'replay: the record has the journaled lines, not the 5 now on disk');

// replay 2: a journal saved by an older change.ts has no agent-reports-read. The step runs live once and is journaled; the old closeout-read and write-change-record values decode against the base schemas.
seedReports('rep-resume');
({ p, r } = await closeRun({}, { name: 'rep-resume' }));
const journal2 = JSON.parse(JSON.stringify(script.journal));
const outcomes2 = JSON.parse(JSON.stringify(script.agentOutcomes));
delete journal2['agent-reports-read'];
const sn1 = stepNames.length;
script.replayJournal = journal2;
script.agentReplay = outcomes2;
try { again = await runAsync('change', p, r.runId); } finally { script.replayJournal = null; script.agentReplay = null; }
// the first run's worktree was already dropped by closeRun, and the replay reuses its journaled path
same(again.result.outcome, 'completed', 'resume: an older journal still completes');
if (!stepNames.slice(sn1).includes('agent-reports-read') || script.journal['agent-reports-read'].count !== 2) fail('resume: the new step runs live and is journaled');
// replay does not decode saved entries, so decode the fixed old values against the schemas the code registered; a missing required key must throw
const oldValues = { 'closeout-read': { ok: true, detail: 'vouched', text: 'x' }, 'write-change-record': { ok: true, path: '/p', detail: 'written' } };
for (const [step, old] of Object.entries(oldValues)) {
  const schema = stepReturns[step];
  if (!schema) fail(`resume: the harness did not record ${step} returns`);
  decodeReply(schema, old, `old ${step}`);
  for (const key of Object.keys(old)) {
    let threw = false;
    try { decodeReply(schema, { ...old, [key]: undefined }, 'bad'); } catch { threw = true; }
    same(threw, true, `resume: ${step} without ${key} must not decode (the guard works)`);
  }
}
delete process.env.AGENT_HARNESS_REPORT_LOG;
console.log(JSON.stringify({ ok: true }));
});
"""


class T3WorkflowsTests(unittest.TestCase):
    def test_merge_gate_blocks_without_a_good_change_record_vouched_intent_and_read_comments(self):
        run_harness("gate-record", GATE_RECORD)

    def test_merge_gate_takes_its_bar_from_the_prs_repo_and_tells_the_coordinator_thread_first(self):
        run_harness("gate-bar", GATE_BAR)

    def test_merge_gate_shared_paths_rechecks_actual_files_both_remotes_incomplete_evidence_and_escalation(self):
        run_harness("gate-shared-paths", GATE_SHARED_PATHS)

    def test_merge_gate_posts_one_status_context_and_a_summary_comment_and_never_deadlocks_a_rerun(self):
        run_harness("gate-status", GATE_STATUS)

    def test_merge_gate_replays_a_real_retry_and_refuses_missing_check_ids(self):
        run_harness("gate-retry", GATE_RETRY)

    def test_merge_gate_waits_for_the_other_checks_itself_and_ignores_its_own_status(self):
        run_harness("gate-wait", GATE_WAIT)

    def test_merge_gate_never_blocks_the_event_loop_and_states_its_trust_boundary(self):
        source = workflow_source("merge-gate.ts")
        self.assertNotIn("execFileSync", source)
        self.assertNotIn("pullRequests.wait(", source)
        # the merge is one head-pinned `gh api PUT` whose answer is read by its text; the T3 `act` call cannot be told to retry "Base branch was modified"
        self.assertNotIn("pullRequests.act", source)
        self.assertIn('"PUT"', source)
        self.assertIn("`sha=${head}`", source)
        header = source[: source.index("import * as fs")]
        self.assertIn("status_write_rule", header)
        self.assertIn("TRUST BOUNDARY", header)
        self.assertIn("foreign-status", header)
        # one status context only: a second context (merge-gate/failed) could never be cleared once posted
        self.assertNotIn("merge-gate/failed", source)

    def test_change_publishes_the_intent_review_and_the_vouched_closeout_on_shartifacts(self):
        run_harness("shartifacts", SHARTIFACTS)

    # 35 s alone, one Node run of the whole watchdog scenario. CI's fast job sets FAST_LANE_SKIP_WATCHDOG=1 and skips it (dotfiles#1941); the full lane (scripts/ci-par.py, CRASH_ID) and a
    # direct run leave it unset and run it, and a PR that changes the watchdog's files runs it in its own ci.yml step.
    @unittest.skipIf(os.environ.get("FAST_LANE_SKIP_WATCHDOG") == "1", "runs in the full lane and on a PR that changes the watchdog's files, not in the fast job")
    def test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates(self):
        run_harness("watchdog", WATCHDOG)

    def test_scan_step_returns_keep_every_new_field_optional_and_the_quiet_text_out(self):
        """A run saved before a change must still resume: every key of `scan-recent-logs` `returns` after the 13 old required ones is wrapped in Schema.optionalKey.
        Generic on purpose: a future unwrapped field fails it too. Only the ids of the quiet threads are journaled."""
        import re

        source = workflow_source("stewards.ts")
        start = source.index('"scan-recent-logs"')
        block = source[source.index("returns: Schema.Struct({", start):]
        # the struct body: from its opening brace to the matching close, counting nested braces and parentheses
        depth, end = 0, 0
        for i, ch in enumerate(block[len("returns: Schema.Struct(") :], start=len("returns: Schema.Struct(")):
            depth += ch in "({"
            depth -= ch in ")}"
            if depth == 0:
                end = i
                break
        body = block[len("returns: Schema.Struct(") : end]
        keys = re.findall(r"^          (\w+): (.*?),?$", body, flags=re.M)
        old = ["enabled", "errorsLastHour", "workflowFailures", "crashedRuns", "notifyFailures", "traceErrors", "planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes", "incompleteApprovals", "candidateCount", "details"]
        self.assertEqual([k for k, _ in keys[: len(old)]], old, "the 13 required keys are the fixed old ones")
        for name, value in keys[len(old) :]:
            self.assertTrue(value.startswith("Schema.optionalKey("), f"{name} must be Schema.optionalKey(...) so an older saved run still decodes")
        names = [k for k, _ in keys]
        self.assertIn("quietItems", names)
        for dead in ("quiet", "quietThreads", "quietToJudge", "quietInfo", "quietLeft"):
            self.assertNotIn(dead, names, f"{dead} is written to the scan row inside the step, not journaled")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
