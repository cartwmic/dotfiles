#!/usr/bin/env python3
"""merge-gate gives `agent-check intent` the exact patch of a public PR, as untrusted evidence beside the file stats, only when publicPatchEvidence passes every check.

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
from test_t3_workflows import run_harness  # noqa: E402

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
same(ok.delivered.startsWith(STATS + '\n\n'), true, 'the file stats come first, as before');
const m = /^UNTRUSTED PUBLIC PR PATCH \((\d+) bytes, sha256 ([0-9a-f]{64})\):[^\n]*\nBEGIN UNTRUSTED PATCH ([0-9a-f]{24})\n([\s\S]*)END UNTRUSTED PATCH \3$/.exec(ok.delivered.slice(STATS.length + 2));
if (!m) fail(`the patch block is missing or malformed: ${JSON.stringify(ok.delivered)}`);
same(m[4], PATCH, 'the text between the markers is the PR patch, byte for byte');
same([Number(m[1]), m[2]], [Buffer.byteLength(PATCH, 'utf8'), sha256(PATCH)], 'the header names the patch size and sha256');
same(ok.row && [ok.row.patch_bytes, ok.row.patch_sha256], [Buffer.byteLength(PATCH, 'utf8'), sha256(PATCH)], 'the check-plan row names the byte count and sha256 of the whole patch sent');
same(fetchedPatch(), true, 'the patch was read from GitHub');
same(ok.row && ok.row.patch, 'sent', 'the check-plan row says the patch was sent');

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


# Over the checker's input limit. A size stand-in (the journey sets SIZE_LIMIT, in bytes) answers `error` with no verdict for a delivered text over
# that size, as the real checker does for an over-limit patch, and passes otherwise. Over: one call, no retry, blocked with the split-the-PR reason.
OVER_LIMIT = r"""
const sizeCalls = path.join(tmpRoot, 'size-check-calls.log');
const sizeBin = fakeBin('size-check', [
  `echo "$@" >> '${sizeCalls}'`,
  `f=""; while [ $# -gt 0 ]; do case "$1" in --diff-stat) f="$2";; esac; shift; done`,
  `if [ "$(wc -c < "$f")" -gt "$SIZE_LIMIT" ]; then echo "intent-preservation: error-let-through"; echo "error: openrouter HTTP 422: prompt over the model's input limit" >&2; exit 0; fi`,
  `echo "intent-preservation: pass"; exit 0`,
].join('\n'));
const sizeCount = () => (fs.existsSync(sizeCalls) ? fs.readFileSync(sizeCalls, 'utf8').trim().split('\n').filter(Boolean).length : 0);
const withLimit = async (limit) => {
  const prev = process.env.MERGE_GATE_AGENT_CHECK_BIN;
  process.env.MERGE_GATE_AGENT_CHECK_BIN = sizeBin;
  process.env.SIZE_LIMIT = String(limit);
  fs.rmSync(sizeCalls, { force: true });
  try { return await runCase({}); } finally { process.env.MERGE_GATE_AGENT_CHECK_BIN = prev; }
};
const over = await withLimit(10);
same(sizeCount(), 1, 'the over-limit patch went to the check once: no retry');
same([over.out.merged, over.out.outcome], [false, 'blocked: plan-check-incomplete'], 'an over-limit patch blocks the PR');
same([over.row.outcome, 'fallback' in over.row], ['incomplete', false], 'the check-plan row is incomplete and has no fallback field');
if (!/split the PR/.test(over.row.detail)) fail(`the block does not tell the author to split the PR: ${JSON.stringify(over.row)}`);
const under = await withLimit(100000000);
same([sizeCount(), under.row.outcome, under.row.patch], [1, 'passed', 'sent'], 'a patch under the limit is judged once and passes');
"""


TYPED_OVERFLOW = r"""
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
    def test_over_limit_fallback_requires_a_pinned_independent_reader(self):
        scenario("public-patch-typed-over-limit", TYPED_OVERFLOW)

    def test_the_public_patch_of_pr_1847_reaches_the_check_byte_for_byte(self):
        self.assertEqual(hashlib.sha256(PATCH.encode("utf-8")).hexdigest(), PATCH_SHA256, "the fixture is not the pinned compare diff")
        scenario("public-patch-positive", POSITIVE)

    def test_a_private_or_unknown_source_repository_sends_the_file_stats_alone(self):
        scenario("public-patch-visibility", VISIBILITY)

    def test_a_fork_or_an_unnamed_source_sends_the_file_stats_alone(self):
        scenario("public-patch-source", SOURCE)

    def test_an_oversized_moved_mismatched_or_partial_patch_sends_the_file_stats_alone(self):
        scenario("public-patch-refusals", REFUSALS)

    def test_an_over_limit_patch_blocks_once_with_the_split_the_pr_reason(self):
        scenario("public-patch-over-limit", OVER_LIMIT)


if __name__ == "__main__":
    unittest.main()
