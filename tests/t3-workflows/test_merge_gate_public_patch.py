#!/usr/bin/env python3
"""Legacy merge checks verify the public compare locally. The decision service sees only file stats.

Positive: PR #1847 (public, from its own repository; head 311756c1..., reviewed base 75d3eda..., two files). Its pinned compare diff is fixtures/public-pr-1847.patch.json (sha256 9dd0cc... once joined), read from GitHub.
A changed base tip blocks the PR before comparison, even when the merge base is unchanged.
Negative: a fork, or a private or internal source repository, gets the file stats alone, byte for byte as before, and names its reason in the check-plan log row. A public PR whose patch cannot be shown whole is refused:
the check does not run and the PR is blocked as plan-check-incomplete, with the reason in the log row. Refused: an unknown source, visibility or file list; a record with no reviewed base; a patch GitHub does not give;
a head or base tip that moved while the patch was read; a different merge base; a patch that is not whole text (a binary file, a hunk one line short, a cut final newline, a stray line) or does not match the file stats.
A PR head that is not the reviewed head is blocked before any patch is read.

Same stand-in T3 runtime as test_t3_workflows.py (run_harness). public_gh.js is the stand-in for the repository, compare and patch routes; the PR's own reads go to the shared stand-in gh.

    python3 -B tests/t3-workflows/test_merge_gate_public_patch.py -v
"""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_t3_workflows import ADOPT_FIXTURE, run_harness  # noqa: E402

HERE = Path(__file__).resolve().parent
# The fixture is stored one line per JSON entry, so its line of one space is not trailing whitespace to git; the patch is those lines joined, plus a final newline.
PATCH = "\n".join(json.loads((HERE / "fixtures" / "public-pr-1847.patch.json").read_text(encoding="utf-8"))["lines"]) + "\n"
PATCH_SHA256 = "9dd0ccbe675564f634c003de93419ab9307d485a8c4e14235599dbc5f376ef29"
HELPER = HERE / "public_gh.js"

# The scenario's own helpers. They run after `head` (the PATCH and HELPER constants) and before each body.
PRELUDE_JS = r"""
const PR = 'https://github.com/cartwmic/dotfiles/pull/1847';
const gateRepo = newRepo(); setBar(gateRepo, 'shared');  // origin cartwmic/dotfiles: the PR's repo, so the shared bar
const HEAD_1847 = '311756c1acaeb2b3f9c09cf0495d078172511f09';
const BASE_1847 = '75d3edaaac788af3b003700eeee2cd701cb3f96e';
const BASE_MOVED = 'f'.repeat(40);
const STATS = 'dot_local/share/agy-shim/bin/executable_agy | +9 -2\ntests/antigravity/test_shim.py | +9 -0';
const FILES = [{ path: 'dot_local/share/agy-shim/bin/executable_agy', additions: 9, deletions: 2 }, { path: 'tests/antigravity/test_shim.py', additions: 9, deletions: 0 }];
const NOT_OWN = 'the PR is not from its own repository (a fork)';
const NOT_KNOWN_SOURCE = "the PR's source is not known";
const NOT_PUBLIC = 'a source repository is not public';
const VIS_UNKNOWN = "a source repository's visibility is not known";
const NOT_WHOLE = 'the patch is not whole text (a cut hunk, a binary file or a repeated file)';
const NO_REVIEW = 'the change record names no reviewed base and head';
const INTENT = 'Keep the agy shim fail-open for every seat but the planner.\n';
const intentFile = path.join(tmpRoot, 'owner-intent-1847.txt');
fs.writeFileSync(intentFile, INTENT);
const PUBLIC = { private: false, visibility: 'public', full_name: 'cartwmic/dotfiles' };
const PRIVATE = { private: true, visibility: 'private', full_name: 'cartwmic/dotfiles' };
script.answer = () => 'merge';

// The stand-in gh for the new routes: PUB_GH_CFG holds the answers, PUB_GH_CALLS logs each call, PUB_GH_NEXT is the shared stand-in.
const pubCfg = path.join(tmpRoot, 'public-gh-cfg.json');
const pubCallsFile = path.join(tmpRoot, 'public-gh-calls.jsonl');
const pubDir = path.join(tmpRoot, 'public-gh-bin');
fs.mkdirSync(pubDir);
fs.writeFileSync(path.join(pubDir, 'gh'), `#!/bin/sh\nexec '${process.execPath}' '${PUB_HELPER}' "$@"\n`, { mode: 0o755 });
process.env.PATH = `${pubDir}:${process.env.PATH}`;
process.env.PUB_GH_CFG = pubCfg;
process.env.PUB_GH_CALLS = pubCallsFile;
process.env.PUB_GH_NEXT = path.join(ghDir, 'gh');
const cfgWith = (over) => fs.writeFileSync(pubCfg, JSON.stringify({ repos: { 'cartwmic/dotfiles': PUBLIC }, mergeBase: BASE_1847, patch: PATCH, ...over }));
const pubCalls = () => (fs.existsSync(pubCallsFile) ? fs.readFileSync(pubCallsFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
const fetchedPatch = () => pubCalls().some((a) => a.includes('Accept: application/vnd.github.diff'));
const compareCalls = (calls) => calls.filter((a) => a.some((x) => String(x).includes('/compare/')));

// One merge-gate run on PR 1847. `cfg` answers the stand-in, `pr` overrides the PR's fields, `record` the change record's.
const runCase = async ({ cfg = {}, pr = {}, record = {}, mode = "pass" } = {}) => {
  cfgWith(cfg);
  fs.rmSync(pubCallsFile, { force: true });
  setGh({ mergeCommit: squashCommit(BASE_1847), pr: { headRefOid: HEAD_1847, baseRefOid: BASE_1847, isCrossRepository: false, headRepository: { name: 'dotfiles', nameWithOwner: 'cartwmic/dotfiles' }, headRepositoryOwner: { login: 'cartwmic' }, changedFiles: 2, files: FILES, state: 'OPEN', body: 'Plane: WORK-12\n', ...pr } });
  setIntentMode(mode);
  clearMerges();
  asks.length = 0;
  const changeRecord = writeRecord({ head: HEAD_1847, baseSha: BASE_1847, checkin: { state: 'passed', head: HEAD_1847, reason: '' }, intentFile, intentSha: sha256(INTENT), ...record });
  const before = intentCalls().length;
  const out = (await runAsync('merge-gate', { project: '/tmp', projectPath: gateRepo, prUrl: PR, changeRecord, intentFile })).result;
  const row = logRows().filter((r) => r.workflow === 'merge-gate' && r.action === 'check-plan' && r.prUrl === PR).pop();
  const ran = intentCalls().length > before;
  return { out, row, ran, delivered: ran ? intentCaptured('delivered') : null, calls: pubCalls() };
};

// A withheld case: the check got the file stats alone, it passed, and the log row says why the patch was not sent.
const statsOnly = (c, reason, what) => {
  same(c.delivered, STATS, `${what}: the check got the file stats alone`);
  same(c.row && c.row.patch, `withheld: ${reason}`, `${what}: the check-plan row says why the patch was withheld`);
  same(c.row && c.row.outcome, 'passed', `${what}: the check ran and passed`);
};

// A refused case: the check never ran, no byte count or sha256 is logged, and the PR is blocked visibly as plan-check-incomplete with that fixed reason.
const refused = (c, reason, what) => {
  same(c.ran, false, `${what}: the intent check did not run`);
  same(c.row && c.row.patch, `refused: ${reason}`, `${what}: the check-plan row says why the patch was refused`);
  same(c.row && c.row.outcome, 'incomplete', `${what}: the check-plan row is incomplete`);
  same(c.row && 'patch_bytes' in c.row, false, `${what}: no byte count is logged for a patch that was not sent`);
  same([c.out.merged, c.out.outcome], [false, 'blocked: plan-check-incomplete'], `${what}: the PR is blocked visibly`);
};
"""


def scenario(name, body):
    head = f"const PATCH = {json.dumps(PATCH)};\nconst PUB_HELPER = {json.dumps(str(HELPER))};\n"
    return run_harness(name, "runScenario(async () => {\n" + head + PRELUDE_JS + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n")


POSITIVE = r"""
const ok = await runCase({});
same(ok.ran, true, 'the intent check ran on PR 1847');
same(ok.delivered, STATS, 'the full public patch never goes to the decision service');
same(ok.row && [ok.row.patch_bytes, ok.row.patch_sha256], [Buffer.byteLength(PATCH, 'utf8'), sha256(PATCH)], 'the locally verified patch is byte-exact');
same(fetchedPatch(), true, 'the legacy patch was verified against GitHub');
same(ok.row.patch, 'verified locally', 'no claim to have sent the whole patch');

// A moved base needs fresh review even when the merge base has not changed.
const moved = await runCase({ pr: { baseRefOid: BASE_MOVED } });
refused(moved, "the PR's base tip is not the reviewed base (stale base)", 'base moved with same merge base');
same(moved.delivered, null, 'no patch was delivered for a stale base');
same([compareCalls(moved.calls).length, fetchedPatch()], [0, false], 'a stale base stops before comparison or patch fetch');
"""

VISIBILITY = r"""
const cases = [
  ['a private base repository', { cfg: { repos: { 'cartwmic/dotfiles': PRIVATE } } }, 'stats', NOT_PUBLIC],
  ['an API error for the base repository', { cfg: { repos: { 'cartwmic/dotfiles': 'error' } } }, 'refused', VIS_UNKNOWN],
  ['no visibility field', { cfg: { repos: { 'cartwmic/dotfiles': { private: false, full_name: 'cartwmic/dotfiles' } } } }, 'refused', VIS_UNKNOWN],
  ['internal visibility', { cfg: { repos: { 'cartwmic/dotfiles': { ...PUBLIC, visibility: 'internal' } } } }, 'stats', NOT_PUBLIC],
];
for (const [what, c, kind, reason] of cases) {
  const r = await runCase(c);
  if (kind === 'stats') statsOnly(r, reason, what);
  else refused(r, reason, what);
  same(fetchedPatch(), false, `${what}: the patch was never read`);
}
"""

SOURCE = r"""
const cases = [
  ['a fork PR', { pr: { isCrossRepository: true, headRepository: { name: 'dotfiles' }, headRepositoryOwner: { login: 'someone' } } }, 'stats', NOT_OWN],
  ['a PR whose source GitHub does not say', { pr: { isCrossRepository: null } }, 'refused', NOT_KNOWN_SOURCE],
  ['a PR with no head repository', { pr: { headRepository: null } }, 'refused', NOT_KNOWN_SOURCE],
  ['a PR whose head belongs to another account', { pr: { headRepositoryOwner: { login: 'someone' } } }, 'refused', NOT_KNOWN_SOURCE],
  ['a PR with no base tip', { pr: { baseRefOid: '' } }, 'refused', "the PR's base tip is not known"],
  ['a PR whose changed-file count is not its file stats', { pr: { changedFiles: 3 } }, 'refused', 'the file stats are not the whole PR'],
];
for (const [what, c, kind, reason] of cases) {
  const r = await runCase(c);
  if (kind === 'stats') statsOnly(r, reason, what);
  else refused(r, reason, what);
  same(compareCalls(r.calls).length, 0, `${what}: nothing was compared`);
  same(fetchedPatch(), false, `${what}: the patch was never read`);
}
"""

REFUSALS = r"""
const big = await runCase({ cfg: { patch: PATCH + '+' + 'x'.repeat(16 * 1024) + '\n' } });
refused(big, NOT_WHOLE, 'an oversized patch');

const unread = await runCase({ cfg: { patch: null } });
refused(unread, 'the patch could not be read', 'a patch GitHub does not give');

const moved = await runCase({ cfg: { moveHead: 'd'.repeat(40) } });
refused(moved, 'the PR changed while its patch was read', 'a head that moved while the patch was read');

const movedBase = await runCase({ cfg: { moveBase: BASE_MOVED } });
refused(movedBase, 'the PR changed while its patch was read', 'a base branch that moved while the patch was read');

const otherBase = await runCase({ cfg: { mergeBase: 'e'.repeat(40) } });
refused(otherBase, 'the reviewed base is not the merge base of the reviewed head', 'a different merge base');
same(fetchedPatch(), false, 'a different merge base: the patch was never read');

const lostFile = await runCase({ cfg: { patch: PATCH.slice(0, PATCH.indexOf('diff --git a/tests/')) } });
refused(lostFile, "the patch's files or line counts are not the PR's file stats", 'a patch that lost its last file');

const cut = await runCase({ cfg: { patch: PATCH.slice(0, -1) } });
refused(cut, NOT_WHOLE, 'a patch cut before its final newline');

const binary = PATCH.slice(0, PATCH.indexOf('diff --git a/tests/')) + 'diff --git a/tests/antigravity/test_shim.py b/tests/antigravity/test_shim.py\nindex 644436512..f2650a4f1 100644\nBinary files a/tests/antigravity/test_shim.py and b/tests/antigravity/test_shim.py differ\n';
const binaryRun = await runCase({ cfg: { patch: binary } });
refused(binaryRun, NOT_WHOLE, 'a binary file in place of its hunks');

const cutHunk = PATCH.replace('@@ -128,6 +128,15 @@', '@@ -128,6 +128,16 @@');
if (cutHunk === PATCH) fail('the fixture has no hunk header to cut');
const cutRun = await runCase({ cfg: { patch: cutHunk } });
refused(cutRun, NOT_WHOLE, 'a hunk one line short of its header, with the file totals unchanged');

const noBase = await runCase({ record: { baseSha: '' } });
refused(noBase, NO_REVIEW, 'a record with no reviewed base');
same(fetchedPatch(), false, 'a record with no reviewed base: the patch was never read');

const wrongHead = await runCase({ pr: { headRefOid: 'c'.repeat(40) } });
same([wrongHead.out.merged, wrongHead.ran, compareCalls(wrongHead.calls).length, fetchedPatch()], [false, false, 0, false], 'a PR head that is not the reviewed head is blocked before any patch is read');
"""


# Older records still have pinned native reviews. An oversized stats check
# needs a further reader with concrete evidence on these exact revisions.
OVER_LIMIT = r"""
const before = intentCalls().length;
const over = await runCase({ mode: 'over-limit' });
same(intentCalls().length - before, 1, 'no retry of an over-limit request');
same([over.out.merged, over.out.outcome], [false, 'blocked: plan-check-incomplete'], 'absent reader evidence blocks');
same(over.row.outcome, 'over-limit', 'typed preflight failure');
let brief = "";
script.reply = (name, opts) => {
  if (name !== 'intent-reader') return passReply(name);
  brief = opts.brief;
  return { verdict: 'pass', base: BASE_1847, head: HEAD_1847, evidence: 'Checked the shim and its tests at the pinned revisions' };
};
const verified = await runCase({ mode: 'over-limit' });
same(verified.out.merged, true, 'pinned tool review resolves the fallback');
if (!brief.startsWith('Seat: Reviewer — ' + seatModels.reviewers[0].label + '\n')) fail('reader brief lacks its configured seat');
if (![BASE_1847, HEAD_1847, INTENT].every(x => brief.includes(x))) fail('reader did not receive the pinned intent');
script.reply = () => ({ verdict: 'pass', base: BASE_MOVED, head: HEAD_1847, evidence: 'stale proof' });
same((await runCase({ mode: 'over-limit' })).out.merged, false, 'wrong reader base blocks');
"""


class PublicPatchEvidence(unittest.TestCase):
    def test_the_public_patch_of_pr_1847_is_verified_locally_byte_for_byte(self):
        self.assertEqual(hashlib.sha256(PATCH.encode("utf-8")).hexdigest(), PATCH_SHA256, "the fixture is not the pinned compare diff")
        scenario("public-patch-positive", POSITIVE)

    def test_a_private_or_unknown_source_repository_sends_the_file_stats_alone(self):
        scenario("public-patch-visibility", VISIBILITY)

    def test_a_fork_or_an_unnamed_source_sends_the_file_stats_alone(self):
        scenario("public-patch-source", SOURCE)

    def test_an_oversized_moved_mismatched_or_partial_patch_sends_the_file_stats_alone(self):
        scenario("public-patch-refusals", REFUSALS)

    def test_only_verified_public_sources_are_spotted(self):
        scenario("spotlight-eligibility", ADOPT_FIXTURE + r"""
script.answer = () => 'approve';
for (const source of [PRIVATE, {...PUBLIC, fork:true}, {...PUBLIC, fork:false, full_name:'other/project'}, 'error']) {
  cfgWith({repos:{'cartwmic/dotfiles':source}});
  const before = intentCalls().length;
  const p = changePayload(repo,{bar:'shared',adoptBranch:'feat',ownerIntent:'Require the hand fix.'});
  const r = await runAsync('change',p);
  same(r.result.outcome, 'completed', 'withheld source still receives full review');
  const record = recordOf(r.result);
  same([record.spotlight.mode,record.spotlight.checked],['withheld',0], 'unverified source withheld');
  same(intentCalls().length,before,'no source disclosure');
  same(r.calls.filter(c=>c.name.startsWith('diff-review-')).length,record.expectedReviewers.length,'complete roster');
}
""")

    def test_no_intent_does_not_report_a_spotter_pass(self):
        scenario("no-intent-spotlight", ADOPT_FIXTURE + r"""
cfgWith({});
script.answer = name => name === 'approve-merge' ? 'merge' : 'approve';
const p = changePayload(repo,{bar:'personal',adoptBranch:'feat'});
const r = await runAsync('change',p);
same(r.result.outcome,'completed','personal adoption without intent');
const record = recordOf(r.result);
same(record.spotlight.mode,'no-intent','no owner intent');
const prUrl = 'https://github.com/cartwmic/scratch/pull/41';
setGh({mergeCommit:squashCommit(record.baseSha,record.tree),pr:{
  headRefOid:record.head,baseRefOid:record.baseSha,body:`Plane: ${p.planeItem}\n`}});
const result = (await runAsync('merge-gate',{project:'/tmp',projectPath:repo,prUrl,changeRecord:recordFileFor(p.name)})).result;
same(result.outcome,'merged','ordinary personal path preserved');
same(logRows().filter(row=>row.prUrl===prUrl && row.action==='check-plan').length,0,'no fabricated spotlight pass');
""")

    def test_disabled_spotting_still_requires_the_stats_gate(self):
        scenario("disabled-spotlight", ADOPT_FIXTURE + r"""
process.env.CHANGE_SPOTTER_SPOTLIGHT = 'off';
script.answer = name => name === 'approve-merge' ? 'merge' : 'approve';
const p = changePayload(repo,{bar:'shared',adoptBranch:'feat',ownerIntent:'Require the hand fix.'});
const r = await runAsync('change',p);
same(r.result.outcome,'completed','full review with spotter off');
const record = recordOf(r.result);
same(record.spotlight.mode,'off','switch applies only to spotting');
same(r.calls.filter(c=>c.name.startsWith('diff-review-')).length,record.expectedReviewers.length,'complete roster');
cfgWith({mergeBase:record.baseSha,patch:gitIn(repo,'diff',record.baseSha,record.head)});
setGh({mergeCommit:squashCommit(record.baseSha,record.tree),pr:{
  headRefOid:record.head,baseRefOid:record.baseSha,body:`Plane: ${p.planeItem}\n`,
  isCrossRepository:false,headRepository:{name:'dotfiles',nameWithOwner:'cartwmic/dotfiles'},
  headRepositoryOwner:{login:'cartwmic'},changedFiles:1,files:[{path:'a.txt',additions:1,deletions:0}]}});
setIntentMode('refused');
const before = intentCalls().length;
const result = (await runAsync('merge-gate',{project:'/tmp',projectPath:gateRepo,prUrl:PR,changeRecord:recordFileFor(p.name)})).result;
same([result.merged,result.outcome],[false,'plan-blocked'],'disabled spotter does not bypass the stats refusal');
same(intentCalls().length,before+1,'stats verdict required');
same(intentCaptured('delivered'),'a.txt | +1 -0','only stats are sent');
same(fetchedPatch(),true,'legacy public compare verified locally');
""")

    def test_adopted_spotlights_survive_only_with_every_native_receipt(self):
        scenario("public-spotlight", ADOPT_FIXTURE + r"""
cfgWith({repos:{'cartwmic/dotfiles':{...PUBLIC, fork:false}}});
script.answer = name => name === 'approve-merge' ? 'merge' : 'approve';
setIntentMode('over-limit');
const briefs = [];
let settle = false;
scripted({'diff-review-*': (name,opts) => {
  const items = JSON.parse(script.journal.spotter).items;
  same(items.map(i=>[i.path,i.reason]), [['a.txt','over-limit']], 'atomic refusal is required');
  for (const item of items) if (!opts.brief.includes(item.id)) fail('spotlight omitted from reviewer brief');
  briefs.push(name);
  const spotlight = settle ? items.map(({id}) => ({id,disposition:'cleared',evidence:'a.txt:1 is the requested change'})) : [];
  return {verdict:'pass',findings:'',deferrals:[],spotlight};
}});
const start = async () => {
  const p = changePayload(repo,{bar:'shared',adoptBranch:'feat',ownerIntent:'Require the hand fix.'});
  return {p, r:await runAsync('change',p)};
};
const bad = await start();
same(fs.existsSync(recordFileFor(bad.p.name)),false,'pass without dispositions produces no record');
same(bad.r.result.outcome,'review-failed','review fails closed');
settle = true;
briefs.length = 0;
const {p,r} = await start();
same(r.result.outcome,'completed','complete dispositions allow review');
const record = recordOf(r.result), changeRecord = recordFileFor(p.name);
same(briefs.length,record.expectedReviewers.length,'full independent roster received spotlight');
same(record.spotlight.mode,'active','public source verified');
const gate = async () => {
  setGh({mergeCommit:squashCommit(record.baseSha,record.tree),pr:{headRefOid:record.head,baseRefOid:record.baseSha,body:`Plane: ${p.planeItem}\n`}});
  return (await runAsync('merge-gate',{project:'/tmp',projectPath:gateRepo,prUrl:PR,changeRecord})).result;
};
const calls = intentCalls().length;
for (const change of [{spotlight:undefined},{reviews:record.reviews.map(v=>({...v,spotlight:[]}))}]) {
  fs.writeFileSync(changeRecord, JSON.stringify({...record,...change}));
  same((await gate()).outcome,'blocked: change-record','altered receipts refused');
}
fs.writeFileSync(changeRecord,JSON.stringify(record));
const result = await gate();
same(result.outcome,'merged','native evidence accepted');
same(intentCalls().length,calls,'no duplicate whole-patch request');
same(fetchedPatch(),false,'verified review does not fetch a patch');
""")

    def test_over_limit_fallback_requires_a_pinned_independent_reader(self):
        scenario("public-patch-over-limit", OVER_LIMIT)


if __name__ == "__main__":
    unittest.main()
