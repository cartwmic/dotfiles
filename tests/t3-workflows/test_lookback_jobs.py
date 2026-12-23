#!/usr/bin/env python3
"""The three look-back jobs (steward-retro, steward-retro-mistakes-report, steward-retro-intent-replay): they run on the desktop only, and the Monday check of merged PRs picks and counts by code.

The daily look-back also covers the linked computers of look_back_computers in schedule-approvals.yaml (workflow_clients/look-back.ts). The program its helpers run there is tested in test_count_days.py.

The workflows run against the strict stand-in for the T3 runtime in harness_lib.py. A missed run is in test_t3_workflows_gate_and_watchdog.py (its missed-wake part).

    python3 tests/t3-workflows/test_lookback_jobs.py
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import node_worker  # noqa: E402
from harness_lib import APPROVALS, EXPECTED_STEWARDS, LINK_RENEW, LOOKBACK_JOBS, REPO, run_harness  # noqa: E402

REGISTER = REPO / "dot_local/share/agent-harness/agents.json"

# Which computer runs what, as the shipped approvals say it.
HOSTS = r"""
runScenario(async () => {
const [moved, stayed] = process.argv.slice(6).map((x) => JSON.parse(x));
replayStandIns();
const shipped = fs.readFileSync(runtimeApprovalsPath, 'utf8');
const reasons = (raw, names, host) => [...new Set(names.map((n) => stewardsMod.scheduleApproval(raw, n, host).reason))];
const where = (raw, names) => ['omarchy', 'agent-host'].map((host) => reasons(raw, names, host));
same(where(shipped, moved), [['ok'], ['host-mismatch']], 'the three jobs: on the desktop, not on the cluster host');
same(where(shipped, stayed), [['host-mismatch'], ['ok']], 'the other stewards and the link renewal: the other way round');

// a whole run of each on both computers
const run = async (host) => {
  process.env.STEWARD_HOSTNAME = host;
  Date.prototype.getDay = () => 1;
  const out = {};
  for (const name of moved) {
    const { result, calls } = await runAsync(name, {});
    out[name] = [result.outcome, calls.length - calls.filter((c) => c.opts.environment).length];
    if (result.outcome === 'skipped-disabled' && !logRows().filter((r) => r.workflow === name).pop().detail.includes(host)) fail(`${name}: the log says on which host it was skipped`);
  }
  return out;
};
script.reply = (_name, opts) => verdicts(opts, allClear());
const RAN = { 'steward-retro': ['healthy', 1], 'steward-retro-mistakes-report': ['precheck-quiet', 0], 'steward-retro-intent-replay': ['healthy', 1] };
const SKIPPED = Object.fromEntries(moved.map((n) => [n, ['skipped-disabled', 0]]));
same([await run('omarchy'), await run('agent-host')], [RAN, SKIPPED], 'each job runs on the desktop and is skipped on the cluster host');

// the way back: the three rows name the cluster host again
const back = moved.reduce((raw, n) => raw.replace(new RegExp(`(\\n  ${n}:\\n(?:    .*\\n)*?    hosts: )\\[omarchy\\]`), '$1[agent-host]'), shipped);
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), back);
same([await run('omarchy'), await run('agent-host')], [SKIPPED, RAN], 'after the revert they run on the cluster host and not here');
console.log(JSON.stringify({ ok: true }));
});
"""

# The rules of the Monday check on their own: no command, no model.
RULES = r"""
runScenario(async () => {
const { pickReplayPrs, withVerdicts } = stewardsMod;
const replayReport = (...args) => { const { replay, ...said } = stewardsMod.replayReport(...args); return said; };
const since = Date.now() - 7 * 24 * 3_600_000;
const pick = (...prs) => pickReplayPrs(prs, since);
same(pick(mergedPr('o/a', 1, 'text\nIntent: x', 3), mergedPr('p/a', 1, 'Intent: y\r\n', 1), mergedPr('o/b', 2, 'the Intent: is not a line of its own', 2), mergedPr('o/c', 3, 'Intent: z', 24 * 7 + 1), mergedPr('o/c', 4, '', 24 * 7 + 1), mergedPr('o/a', 5, '', 4)),
  { picked: ['p/a#1', 'o/a#1'], later: [], without: ['o/b#2', 'o/a#5'] }, 'newest first; two owners of one repository name are two PRs; an old one is out');
const many = pick(...Array.from({ length: 12 }, (_, i) => mergedPr('o/a', i + 1, 'Intent: x', 12 - i)));
same([many.picked.length, many.picked[0], many.later, many.without], [10, 'o/a#12', ['o/a#2', 'o/a#1'], []], 'the newest ten; the others are kept apart, not dropped');
same(pick(), { picked: [], later: [], without: [] }, 'an empty week');

const ok = (pr) => ({ pr, code: 0, why: '' });
const bad = (pr, why) => ({ pr, code: 2, why });
const list = (picked, later = [], without = []) => ({ picked, later, without });
same(replayReport([ok('o/a#3')], list(['o/a#3'])), { top: '1 checked.', rest: 'No other PR was merged in the last 7 days.', finding: false }, 'all checked, and no other');
same(replayReport([ok('o/a#3')], list(['o/a#3'], ['o/b#9', 'o/a#2'], ['o/a#1', 'p/a#1'])), {
  top: '1 checked.',
  rest: 'Other PRs merged in the last 7 days, not checked: 4.\nThey name an approved request, but there are 10 newer ones (2): o/b #9; o/a #2.\nThey name no approved request (2): o/a #1; p/a #1.', finding: false,
}, 'PRs that were not picked are no finding, and each number is there with its repository');
same(replayReport([ok('o/a#3'), bad('p/a#3', 'exit 2: it is gone'), bad('o/b#1', 'it ran out of time')], list([])).top, '1 checked. Picked but not checked (2): p/a#3 (exit 2: it is gone); o/b#1 (it ran out of time).', 'a pass of one PR does not clear another with the same repository name');
same([replayReport([ok('o/a#3'), bad('o/a#4', 'x')], list([])).finding, replayReport([bad('o/a#4', 'x')], list([])).finding], [true, true], 'a picked PR that could not be checked is a finding');
same(replayReport([bad('o/a#4', 'x')], list([])).top, '0 checked. Picked but not checked (1): o/a#4 (x).', 'none of the picked ones');
const none = replayReport([], list([], [], ['o/a#1']));
same([none.top, none.finding], ['0 checked: no PR merged in the last 7 days names an approved request.', true], 'none picked is a finding');
same(replayReport([ok('o/a#3')], list(['o/a#3']), 7).rest, 'No other PR was merged in the last 7 days.\nGitHub counted 7 more merged PRs than it listed: their numbers are not known.', 'what GitHub left out is said');

// only a PR with a `Reviewed:` line counts
const three = stewardsMod.replayReport([ok('o/a#1'), ok('o/a#12'), ok('p/a#1'), bad('o/b#1', 'x')], list([]));
const counted = (reply) => { const r = withVerdicts(three, reply); return [r.report.top, r.report.finding, r.reply]; };
same(counted('Reviewed: o/a#1\n- `Reviewed: o/a#12`\nReviewed: p/a#1\n\nNONE'), ['3 checked. Picked but not checked (1): o/b#1 (x).', true, 'NONE'], 'all three; the lines go');
same(counted('Reviewed: o/a#12\nPR o/a#1 departs'), ['1 checked. Picked but not checked (3): o/b#1 (x); o/a#1 (its reviewer gave no verdict); p/a#1 (its reviewer gave no verdict).', true, 'PR o/a#1 departs'], 'a number that only begins the same, the same number elsewhere and a mention in the text are no verdict');
same(withVerdicts(stewardsMod.replayReport([ok('o/a#1')], list([])), 'Reviewed: o/a#1\nNONE').report.finding, false, 'all reviewed is no finding');
console.log(JSON.stringify({ ok: true }));
});
"""

# What a Monday run does with them: the report, the log, the card and the notice.
RUN = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
Date.prototype.getDay = () => 1;
const NAME = 'steward-retro-intent-replay';
replayStandIns();
const NOTICE = 'is waiting on the owner';
const run = async (reply = allClear(), silent = []) => {
  for (const f of [path.join(tmpState, 'agent-ops', 'workflows.jsonl'), t3SendLog]) fs.rmSync(f, { force: true });
  asks.length = 0;
  script.reply = (_name, opts) => verdicts(opts, reply, silent);
  const r = await runAsync(NAME, {});
  const rows = logRows().filter((x) => x.workflow === NAME && x.action === 'scheduled-run' && x.outcome !== 'thread-saved');
  const notices = sends().filter((m) => m.stdin.includes(NOTICE)).map((m) => m.stdin);
  same(notices.length, asks.length, 'a card and its notice to the coordinator go together');
  return { ...r.result, opts: r.calls[0]?.opts, brief: r.calls[0]?.opts.brief, turns: r.calls.length, rows, cards: asks.map((a) => a.opts.title), notices };
};
const outcomes = (r) => r.rows.map((x) => x.outcome);

// 12 PRs name a request, 60 do not
const without = Array.from({ length: 60 }, (_, i) => mergedPr('o/b', 100 + i, 'no request', 1));
writeMergedPrs(...Array.from({ length: 12 }, (_, i) => mergedPr('o/a', i + 1, 'Intent: x', 20 - i)), ...without);
let r = await run();
same([r.outcome, r.turns, r.cards.length, outcomes(r)], ['healthy', 1, 0, ['healthy']], 'nothing departs: one row, no card');
const numbers = (text) => [...text.matchAll(/#(\d+)/g)].map((m) => Number(m[1])).sort((a, b) => a - b);
const notChecked = [1, 2, ...without.map((pr) => pr.number)];
same([r.summary.split('\n')[0], numbers(r.summary)], ['10 checked.', notChecked], 'the report: how many were checked, and every number that was not');
same(r.rows[0].detail, r.summary, 'the whole report is in the log row');
for (const n of [3, 12]) if (!r.brief.includes(`### o/a#${n}\n## Owner intent of o/a#${n}`)) fail(`the model gets the block of PR ${n}: ${r.brief}`);
same([...r.brief.matchAll(/^### /gm)].length, 10, 'the model gets the ten picked PRs and no other');
same([r.opts.quiet, r.opts.timeout], ['30 minutes', '60 minutes'], 'one slow reviewer does not end the wait for the report');

// the model finds a departure: the count stands above it, on the card and in the notice
r = await run('PR o/a#5 departs: PAGE-LINK');
same([r.outcome, r.cards.length, outcomes(r)], ['flagged', 1, ['flagged', 'flag-answered:approve']], 'a departure is a finding');
same([r.summary.split('\n').slice(0, 2), numbers(r.summary)], [['10 checked.', 'PR o/a#5 departs: PAGE-LINK'], [...notChecked, 5].sort((a, b) => a - b)], 'the count, the finding, then the other numbers');
same(r.rows[0].detail, r.summary, 'the whole report is in the row of a finding too');
for (const text of [r.cards[0], r.notices[0]]) if (!text.includes('10 checked.') || !text.includes('PAGE-LINK')) fail(`the card and the notice say both: ${text}`);

// a reviewer that gave no verdict, and a turn that ended before its reviewers: named by code, and a finding whatever status the model gives
r = await run(allClear(), ['o/a#5']);
same([r.outcome, r.cards.length, r.summary.split('\n').slice(0, 2)], ['flagged', 1, ['9 checked. Picked but not checked (1): o/a#5 (its reviewer gave no verdict).', 'Nothing new.']], 'one reviewer fails');
for (const status of ['healthy', 'finding', 'could-not-finish']) {
  for (const text of ['', 'The reviewers are running; I will report when they end.']) {
    r = await run({ status, text }, Array.from({ length: 12 }, (_, i) => `o/a#${i + 1}`));
    same([r.outcome, r.cards.length, r.summary.startsWith('0 checked. Picked but not checked (10): o/a#12 (its reviewer gave no verdict); ')], ['flagged', 1, true], `the turn ends early: ${status} ${text}`);
  }
}
r = await run({ status: 'could-not-finish', text: 'shartifacts does not answer' });
same([r.outcome, r.cards.length, outcomes(r), r.summary.split('\n').slice(0, 2)], ['incomplete', 0, ['incomplete'], ['10 checked.', 'shartifacts does not answer']], 'every verdict is there, and the page is not');

// one of the ten cannot be checked: named with the reason, no all-clear, and the model gets only the nine others
standIn('review-intent', 'case "$2" in o/a#7) echo "review-intent: a warning first" >&2; echo "review-intent: the request is gone" >&2; exit 2;; esac; echo "## Owner intent of $2"');
r = await run();
same([r.outcome, r.cards.length, ...r.summary.split('\n').slice(0, 2)], ['flagged', 1, '9 checked. Picked but not checked (1): o/a#7 (exit 2: review-intent: a warning first review-intent: the request is gone).', 'Nothing new.'], 'one of ten fails: a finding, though the model found nothing');
if (r.brief.includes('### o/a#7') || !r.notices[0].includes('o/a#7')) fail(`PR 7 goes to the coordinator, not to the model: ${r.notices[0]}`);
same((await run('PR o/a#5 departs')).summary.split('\n')[1], 'PR o/a#5 departs', 'and a departure of another one still stands below it');

// nothing could be checked, in three ways: no model starts, no all-clear, a card and a notice
standIn('review-intent', 'echo "review-intent: no" >&2; exit 2');
const nothing = async (what, top) => {
  r = await run();
  same([r.outcome, r.turns, r.cards.length, outcomes(r)], ['flagged', 0, 1, ['flagged', 'flag-answered:approve']], what);
  if (!r.summary.startsWith(top) || !r.cards[0].includes(top) || !r.notices[0].includes(top)) fail(`${what}: ${JSON.stringify([r.summary, r.cards, r.notices])}`);
};
await nothing('every picked PR fails', '0 checked. Picked but not checked (10): o/a#12 (exit 2: review-intent: no); o/a#11');
standIn('review-intent', 'echo "## Owner intent of $2"');
writeMergedPrs(...without);
await nothing('no PR names a request', '0 checked: no PR merged in the last 7 days names an approved request.');
same(numbers(r.rows[0].detail), without.map((pr) => pr.number), 'the numbers are in the log row');
standIn('gh', 'echo "HTTP 503" >&2; exit 1');
await nothing('GitHub fails', '0 checked: the list of merged PRs could not be read (exit 1: HTTP 503).');
standIn('gh', 'echo "<html>"');
await nothing('GitHub answers something else', '0 checked: the list of merged PRs could not be read (');
script.timeoutAsks.add('steward-flag');
r = await run();
same([r.outcome, outcomes(r)], ['flag-timeout', ['flagged', 'flag-timeout']], 'a card nobody answers ends as it does for a finding of a model');
script.timeoutAsks.delete('steward-flag');

// a PR that is on GitHub's count and not on its list
fs.writeFileSync(mergedPrsFile, JSON.stringify({ count: 3, prs: [mergedPr('o/a', 1, 'Intent: x', 1)] }) + '\n');
standIn('gh', `cat '${mergedPrsFile}'`);
if (!/GitHub counted 2 more merged PRs than it listed/.test((await run()).summary)) fail('what GitHub did not list is said');
console.log(JSON.stringify({ ok: true }));
});
"""

# The list of other computers, from the text of the approvals file.
LIST = r"""
runScenario(async () => {
const { linkedComputers } = lookBack;
const row = (name, more = {}) => JSON.stringify({ id: `id-${name}`, name, folder: '/f', ...more });
const read = (text) => { try { return linkedComputers(text).map((c) => c.name); } catch (err) { return err.message; } };
const list = (...rows) => `version: 1\nlook_back_computers:\n${rows.map((r) => `  - ${r}\n`).join('')}schedules:\n  a:\n    enabled: true\n`;
same(read(fs.readFileSync(approvalsPath, 'utf8')), ['agent-host', 'budget-steward', 'homelab-steward', 'spotify-steward'], 'the shipped list');
same([read(list(row('a'))), read(list(row('a'), row('b')))], [['a'], ['a', 'b']], 'a row more is a computer more');
same(['version: 1\nschedules:\n', 'look_back_computers: []\nschedules:\n', 'look_back_computers:   # none\nschedules:\n', list()].map(read), [[], [], [], []], 'no list and an empty list are no other computer');
const broken = {
  'not JSON': [list('{"id": "x", name: a}'), 'line 3'],
  'a text': [list('agent-host'), 'line 3'],
  'a list written on the key line': ['look_back_computers: [agent-host]\n', 'same line'],
  'a line that is no row': [list(row('a')).replace('schedules:', '  b: 1\nschedules:'), 'line 4: not a row'],
  'rows under []': [list(row('a')).replace('computers:', 'computers: []'), 'line 3: not a row'],
  'the list twice': [list(row('a')) + list(row('b')), 'there twice'],
  'the same computer twice': [list(row('a'), row('b', { id: 'id-a' })), 'line 4: its id or name is there twice'],
  'the same name twice': [list(row('a'), row('a', { id: 'other' })), 'line 4: its id or name is there twice'],
  'a key it does not know': [list(row('a', { modle: 'x' })), '`modle` is not one of'],
  'no id': [list(row('a', { id: '' })), 'needs an id'],
  'a name that is a sentence': [list(row('a b')), 'a name of lowercase letters'],
  'a folder from the home': [list(row('a', { folder: '~/x' })), 'full path'],
  'half a model': [list(row('a', { model: { instanceId: 'pi' } })), 'needs an instanceId and a model'],
};
for (const [what, [text, why]] of Object.entries(broken)) if (typeof read(text) !== 'string' || !read(text).includes(why)) fail(`${what}: ${JSON.stringify(read(text))}`);
console.log(JSON.stringify({ ok: true }));
});
"""

# A run of the daily look-back over the linked computers: who is asked, what is used, what the report says.
COMPUTERS = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const NAME = 'steward-retro';
const cfg = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
const shipped = fs.readFileSync(cfg, 'utf8');
const setList = (text) => fs.writeFileSync(cfg, shipped.replace(/look_back_computers:\n(  - .*\n)+/, text));
const day = (n) => { Date.prototype.getDay = () => n; };
day(2);
const run = async (reply = allClear()) => {
  for (const f of [path.join(tmpState, 'agent-ops', 'workflows.jsonl'), t3SendLog]) fs.rmSync(f, { force: true });
  asks.length = 0;
  script.reply = () => reply;
  const { result, calls } = await runAsync(NAME, {});
  const rows = logRows().filter((x) => x.workflow === NAME && x.action === 'scheduled-run' && x.outcome !== 'thread-saved');
  const helpers = calls.filter((c) => c.name !== 'run-steward');
  return { ...result, helpers, turns: calls.length - helpers.length, brief: calls.find((c) => c.name === 'run-steward')?.opts.brief, rows, cards: asks.map((a) => a.opts.title) };
};
const top = (r) => r.summary.split('\n')[0];
const answer = (answers) => { script.computer = (name, opts) => (answers[name] ?? computerRead)(opts); };
const FOUR = ['agent-host', 'budget-steward', 'homelab-steward', 'spotify-steward'];
const ALL_READ = 'Read: omarchy (this computer), agent-host, budget-steward, homelab-steward, spotify-steward. Not read: none.';

// everything read, nothing found
let r = await run();
same([r.outcome, r.summary, r.cards.length, r.turns], ['healthy', `${ALL_READ}\nNothing new.`, 0, 1], 'all five read');
same(r.rows.map((x) => [x.outcome, x.detail, x.read, x.not_read]), [['healthy', r.summary, ['omarchy', ...FOUR], []]], 'one row names the computers');
same(r.helpers.map((c) => [c.name, c.opts.environment]), lookBack.linkedComputers(shipped).map((c) => [`read-${c.name}`, c.id]), 'one helper on each computer of the list and nowhere else');
same([...new Set(r.helpers.map((c) => c.opts.timeout))], ['10 minutes'], 'the time limit is T3\'s');
same(allCalls.pop(), { n: 4, concurrency: 'unbounded' }, 'side by side');
const scout = modelOf(seatModels.scout);
same(r.helpers.map((c) => c.opts.model), [scout, { instanceId: 'pi', model: 'steward-hub/claude-sonnet-5-5' }, scout, scout], 'the model for scheduled reads, and the one of the row that names its own');
for (const { opts } of r.helpers) if (!/^Seat: Scout — \S/.test(opts.brief) || !opts.brief.includes('count_days.py 1`') || !opts.brief.includes('last 24 hours') || !opts.brief.includes('at most 6') || !opts.brief.includes('`skipped-` is normal')) fail(`the brief of a helper: ${opts.brief.slice(0, 900)}`);
day(1);
if (!(await run()).helpers.every((c) => c.opts.brief.includes('count_days.py 7`'))) fail('on Mondays the last 7 days');
day(2);

// many failed runs on one computer: the number and the computer are in the report, whatever the model says, and the model has the counts and the findings
const mistakes = Array.from({ length: 8 }, (_, i) => ({ what: `pattern ${i + 1}`, count: 9 - i, where: 'guard.jsonl', fix: 'do\nthis' }));
answer({ 'read-homelab-steward': (o) => computerRead(o, { t3_runs: { 'seat-lead': { completed: 100, failed: 70 }, pi: { completed: 2, failed: 1 } } }, mistakes) });
r = await run('homelab-steward: 71 failed runs.');
same([r.outcome, r.summary], ['flagged', `${ALL_READ}\nhomelab-steward: 71 failed runs.\nFailed T3 runs on the other computers: homelab-steward 71 of 173.`], 'failed runs');
if (!r.brief.includes('"failed":70') || !r.brief.includes('- pattern 6 (4 times; guard.jsonl) Fix: do this') || r.brief.includes('pattern 7')) fail(`the look-back gets the counts and six findings: ${r.brief}`);

// a log that is not there is named, and is no finding; one that is there and cannot be read is
answer({ 'read-budget-steward': (o) => computerRead(o, { missing: ['refused actions', 'landings'], logs: { 'scheduled runs': { rows: 5, last: '', skipped: 2 }, x: { rows: 1, last: '', skipped: 0 } } }) });
r = await run();
same([r.outcome, r.summary], ['healthy', `${ALL_READ}\nNothing new.\nLog rows that could not be read: budget-steward (2 in scheduled runs).\nNot on that computer: budget-steward (refused actions, landings).`], 'a missing log');
answer({ 'read-agent-host': (o) => computerRead(o, { failed: { 'T3 runs': 'DatabaseError' } }) });
r = await run();
same([r.outcome, r.summary], ['flagged', `${ALL_READ}\nNothing new.\nThere, but could not be read: agent-host (T3 runs: DatabaseError).`], 'a log that cannot be read');

// one computer is not read, in every way that can happen: named with the reason, no all clear, a card; the others still count
const changed = (change) => (o) => { const v = computerRead(o); return { ...v, ...change(v) }; };
const recount = (change) => changed((v) => { const json = JSON.stringify({ ...JSON.parse(v.json), ...change }); return { json, check: sha16(json) }; });
const wrong = {
  'its numbers do not match their check code': changed((v) => ({ json: v.json.replace('"days":1', '"days":2') })),
  'its numbers are not JSON': changed(() => ({ json: 'x', check: sha16('x') })),
  'its numbers come from another program or another time': recount({ days: 7 }),
  'its numbers come from another program or another time ': recount({ program: 'another' }),
  'its helper could not read it: there is no python': changed(() => ({ status: 'not-read', why: 'there is no python.' })),
};
const notRead = async (why) => {
  r = await run();
  same([r.outcome, r.summary, r.cards.length], ['flagged', `Read: omarchy (this computer), agent-host, budget-steward, homelab-steward. Not read: spotify-steward (${why}).\nNothing new.`, 1], `not read: ${why}`);
  same([r.rows[0].read, r.rows[0].not_read], [['omarchy', ...FOUR.slice(0, 3)], ['spotify-steward']], 'the row');
  if (!r.cards[0].includes(`spotify-steward (${why})`) || !r.brief.includes(`### spotify-steward\nNot read: ${why}.`)) fail(`the card and the brief say it: ${r.cards[0]}`);
};
for (const [why, reply] of Object.entries(wrong)) { answer({ 'read-spotify-steward': reply }); await notRead(why.trim()); }
// a text that is only an all-clear word is left out of a finding, and nothing else is
answer({ 'read-spotify-steward': changed(() => ({ status: 'not-read', why: 'x' })) });
for (const [text, kept] of [['HEALTHY', false], ['**None.**', false], ['Nothing to report.', false], ['', false], ['None of the failures repeat.', true], ['Healthy, and the queue is empty again.', true]]) {
  for (const status of ['healthy', 'finding']) same((await run({ status, text })).summary.split('\n').slice(1), kept ? [text] : [], `${status}: ${text}`);
}
answer({});
same((await run(allClear('NONE'))).summary, `${ALL_READ}\nNONE`, 'an all-clear keeps its word');
script.fails = (name) => (name === 'read-spotify-steward' ? 'the agent could not be started: it does not answer' : null);
await notRead('the agent could not be started: it does not answer');
same(top(await run('a pattern')), top(r), 'a finding of the model stands below it');
if (!(await run('a pattern')).summary.includes('\na pattern')) fail('and is kept');
script.fails = () => null;

// the model could not do its work: no card, no all-clear; the row and the notice still say which computers were read
answer({ 'read-agent-host': (o) => computerRead(o, { failed: { 'T3 runs': 'DatabaseError' } }) });
r = await run({ status: 'could-not-finish', text: 'The session records are gone.' });
same([r.outcome, r.summary, r.cards.length, r.rows.map((x) => [x.outcome, x.detail])], ['incomplete', `${ALL_READ}\nThe session records are gone.\nThere, but could not be read: agent-host (T3 runs: DatabaseError).`, 0, [['incomplete', r.summary]]], 'could not finish');
if (!sends().some((m) => m.stdin.includes('ended: incomplete') && m.stdin.includes(ALL_READ))) fail(`the coordinator is told: ${JSON.stringify(sends())}`);

// the turn ends while its script still runs: the report of the later turn stands between the lines of this workflow
answer({});
const minute = (n) => n * 60_000;
script.turns = () => [{ startedAt: 0, endedAt: minute(3), said: 'Still running.' }, { startedAt: minute(13), endedAt: minute(15), said: 'done', submitted: { status: 'finding', text: 'a pattern' } }];
r = await run();
same([r.outcome, r.summary, r.cards.length], ['flagged', `${ALL_READ}\na pattern`, 1], 'the later report');
script.turns = null;

// the list decides
setList('look_back_computers:\n  - {"id": "one", "name": "only-one", "folder": "/f"}\n');
r = await run();
same([r.helpers.map((c) => c.opts.environment), top(r)], [['one'], 'Read: omarchy (this computer), only-one. Not read: none.'], 'a list of one');
for (const none of ['', 'look_back_computers: []\n']) {
  setList(none);
  r = await run();
  same([r.outcome, r.helpers.length, r.turns, top(r), r.brief.includes('Other computers.')], ['healthy', 0, 1, 'Read: omarchy (this computer). No other computer is on the list.', false], 'no other computer');
}
setList('look_back_computers:\n  - agent-host\n');
r = await run();
same([r.outcome, r.helpers.length, r.turns, r.rows.map((x) => x.outcome)], ['config-failed', 0, 0, ['config-failed']], 'a broken list stops the run');
if (!/look_back_computers, line \d+: /.test(r.summary) || !sends().some((m) => m.stdin.includes('config-failed'))) fail(`and is told: ${r.summary}`);

// the Monday report: the same helpers, for the counts only. It gets the sentence for its top and the numbers for its tables, and its row names the computers
fs.writeFileSync(cfg, shipped);
day(1);
const args = path.join(tmpRoot, 'report-args.json');
const URL_LINE = 'https://shartifacts.example/a/1';
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report', `python3 -c 'import json, sys; json.dump(sys.argv[1:], open("${args}", "w"))' "$@"\necho ${URL_LINE}`);
const REPORT = 'steward-retro-mistakes-report';
const report = async () => {
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  asks.length = 0;
  const { result, calls } = await runAsync(REPORT, {});
  const [, computers, , others] = JSON.parse(fs.readFileSync(args, 'utf8'));
  return { ...result, calls, computers, others: JSON.parse(others), rows: logRows().filter((x) => x.workflow === REPORT && x.action === 'scheduled-run'), cards: asks.map((a) => a.opts.title) };
};
answer({ 'read-agent-host': (o) => computerRead(o, { refused: { merge: 2 }, missing: ['landings'] }, mistakes) });
r = await report();
same([r.outcome, r.summary, r.cards.length, r.computers], ['precheck-quiet', URL_LINE, 0, ALL_READ], 'the Monday report, all read');
same(r.calls.map((c) => c.name), FOUR.map((n) => `read-${n}`), 'four helpers and no other model');
for (const { opts } of r.calls) if (!opts.brief.includes('count_days.py 7`') || !opts.brief.includes('Leave `mistakes` empty')) fail(`counts of 7 days and nothing else: ${opts.brief.slice(0, 1500)}`);
same([r.others.map((o) => Object.keys(o)), r.others[0].counts.refused], [FOUR.map(() => ['name', 'counts']), { merge: 2 }], 'the numbers for the tables, and no words of a helper');
same(r.rows.map((x) => [x.outcome, x.detail, x.read, x.not_read]), [['precheck-quiet', URL_LINE, ['omarchy', ...FOUR], []]], 'its row');
script.fails = (name) => (name === 'read-spotify-steward' ? 'it is off' : null);
r = await report();
same([r.outcome, r.summary.split('\n').slice(0, 2), r.cards.length, r.others[3]], ['flagged', ['Read: omarchy (this computer), agent-host, budget-steward, homelab-steward. Not read: spotify-steward (it is off).', URL_LINE], 1, { name: 'spotify-steward', notRead: 'it is off' }], 'one not read: a finding, with the page');
same(r.rows.map((x) => [x.outcome, x.not_read]).slice(0, 2), [['precheck-quiet', ['spotify-steward']], ['flagged', ['spotify-steward']]], 'the row with the page address stays');
script.fails = () => null;
console.log(JSON.stringify({ ok: true }));
});
"""

# A try-out (`t3 workflow start <job> --input '{"tryOut":true}'`): the same run, but nothing of it reaches the real log, the owner, the coordinator, the saved threads or the page.
TRY_OUT = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const [RETRO, REPORT, REPLAY] = ['steward-retro', 'steward-retro-mistakes-report', 'steward-retro-intent-replay'];
const day = (n) => { Date.prototype.getDay = () => n; };
day(3);
replayStandIns();
const realLog = path.join(tmpState, 'agent-ops', 'workflows.jsonl');
const own = path.join(tmpState, 'look-back-try-out');
const ownLog = path.join(own, 'runs.jsonl');
const threads = process.env.STEWARD_THREADS_PATH;
fs.writeFileSync(threads, '{"steward-retro":"daily","steward-retro-lead":"lead"}');
const read = (file) => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : '');
const run = async (name, payload, reply = allClear()) => {
  for (const f of [realLog, ownLog, t3SendLog]) fs.rmSync(f, { force: true });
  asks.length = 0;
  script.reply = (_name, opts) => verdicts(opts, reply);
  const { result, calls } = await runAsync(name, payload);
  return { ...result, calls, model: calls.find((c) => c.name.startsWith('run-steward'))?.opts, rows: read(ownLog).trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) };
};
const tryOut = async (name, reply, input = { tryOut: true }) => {
  const r = await run(name, input, reply);
  same([read(realLog), asks.length, sends().length], ['', 0, 0], `${name}: no row in the real log, no card, no message (${r.outcome})`);
  same(read(threads), '{"steward-retro":"daily","steward-retro-lead":"lead"}', `${name}: the saved threads stay`);
  if (r.rows.length !== 1 || r.rows[0].outcome !== (r.outcome === 'failed' ? 'turn-failed' : r.outcome) || r.rows[0].workflow !== name) fail(`${name}: one row in its own log: ${JSON.stringify([r.outcome, r.rows])}`);
  if (r.model && (r.model.thread || !r.model.title.includes('try-out') || !r.model.brief.includes('This is a try-out'))) fail(`${name}: a new thread that knows it: ${JSON.stringify(r.model).slice(0, 400)}`);
  return r;
};
const days = (r) => [...new Set(r.calls.filter((c) => c.opts.environment).map((c) => /count_days\.py (\d)`/.exec(c.opts.brief)[1]))].join();

// the daily look-back: the same helpers; a finding and an all-clear; the Monday version only when it is asked for
let r = await tryOut(RETRO, 'a pattern');
same([r.outcome, r.rows[0].detail, r.rows[0].read.length, r.calls.length, days(r), r.model.brief.includes('It is Monday'), r.model.brief.includes('a check keeps you read-only')], ['flagged', r.summary, 5, 5, '1', false, true], 'a finding');
same((await tryOut(RETRO)).outcome, 'healthy', 'an all-clear');
r = await tryOut(RETRO, allClear(), { tryOut: true, monday: true });
same([days(r), r.model.brief.includes('It is Monday')], ['7', true], 'the Monday version, on a Wednesday');
same((await tryOut(RETRO, { status: 'could-not-finish', text: 'no records' })).outcome, 'incomplete', 'a try-out that could not finish');
day(1);
same(days(await tryOut(RETRO)), '1', 'on a Monday too, only when it is asked for');
day(3);

// what goes wrong is told to nobody
script.fails = (name) => (name === 'read-spotify-steward' ? 'it is off' : null);
same((await tryOut(RETRO)).outcome, 'flagged', 'one computer not read');
script.fails = (name) => (name.startsWith('run-steward') ? 'it broke' : null);
same((await tryOut(RETRO)).outcome, 'failed', 'the model fails');
script.fails = () => null;
const cfg = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
const shipped = fs.readFileSync(cfg, 'utf8');
fs.writeFileSync(cfg, shipped.replace('look_back_computers:', 'look_back_computers:\n  - broken'));
same((await tryOut(RETRO)).outcome, 'config-failed', 'a broken list');
fs.writeFileSync(cfg, shipped);

// the report, on a Wednesday: not published, in a folder of its own that starts with the saved weeks
const realState = path.join(tmpState, 'mistakes-report');
fs.mkdirSync(path.join(realState, 'snapshots'), { recursive: true });
fs.writeFileSync(path.join(realState, 'snapshots', 'week.json'), '{}');
const page = path.join(own, 'mistakes-report', 'page.html');
const args = path.join(tmpRoot, 'report-args');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('try-report', `echo "$*" > '${args}'\nfor last; do :; done\nls "$last/snapshots" >> '${args}'\necho page > "$last/page.html"\necho "page written to $last/page.html"`);
r = await tryOut(REPORT);
same([r.outcome, r.rows[0].detail, read(page)], ['precheck-quiet', page, 'page\n'], 'the row names the page file');
if (!read(args).endsWith(` --no-publish --state-dir ${path.dirname(page)}\nweek.json\n`)) fail(`not published, and it has the saved weeks: ${read(args)}`);
same(fs.readdirSync(realState), ['snapshots'], 'the real folder stays as it is');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('published', 'echo https://shartifacts.example/a/1');
same((await tryOut(REPORT)).outcome, 'precheck-failed', 'a report that did publish is no good try-out');

// the Monday check, on a Wednesday; the refusals of review-intent go to a log of its own too
writeMergedPrs(mergedPr('o/a', 1, 'Intent: x', 1), mergedPr('o/a', 2, 'Intent: x', 2));
standIn('review-intent', 'echo refused >> "$AGENT_HARNESS_GUARD_LOG"; [ "$2" = "o/a#1" ] || { echo "not here" >&2; exit 2; }; echo "## Owner intent of $2"');
r = await tryOut(REPLAY, 'o/a#1 departs');
same([r.outcome, r.summary.split('\n').slice(0, 2)], ['flagged', ['1 checked. Picked but not checked (1): o/a#2 (exit 2: not here).', 'o/a#1 departs']], 'the Monday check');
if (!/nothing stops you: publish no page.*no comment.*in your reply/.test(r.model.brief) || /keeps you read-only/.test(r.model.brief)) fail(`what it is asked, and that nothing stops it: ${r.model.brief}`);
same(read(path.join(own, 'guard.jsonl')), 'refused\nrefused\n', 'the refusals');
standIn('review-intent', 'exit 2');
r = await tryOut(REPLAY);
same([r.outcome, r.calls.length], ['flagged', 0], 'none checked: no model');

// only on the computer of the job, and only while the job is on
process.env.STEWARD_HOSTNAME = 'agent-host';
for (const name of [RETRO, REPORT, REPLAY]) same([(r = await tryOut(name)).outcome, r.calls.length], ['skipped-disabled', 0], `${name} on another computer`);
process.env.STEWARD_HOSTNAME = 'omarchy';

// an input that is not exactly a try-out starts nothing: it never becomes a real run
const other = [{ tryout: true }, { tryOut: false }, { tryOut: 'true' }, { tryOut: true, x: 1 }, { monday: true }, { tryOut: true, monday: false }, { tryOut: true, scheduledAt: 'now' }];
for (const name of [RETRO, REPORT, REPLAY]) {
  for (const input of name === RETRO ? other : [...other, { tryOut: true, monday: true }]) {
    r = await run(name, input);
    same([r.outcome, r.calls.length, r.rows, read(realLog), asks.length], ['bad-input', 0, [], '', 0], `${name} ${JSON.stringify(input)}`);
  }
}
// T3 drops the fields a payload does not name, so a mistyped one would not be seen: these three take every field
for (const w of registered.filter((x) => x.name.startsWith('steward-'))) same('_rec' in w.opts.payload, [RETRO, REPORT, REPLAY].includes(w.name), `the payload of ${w.name}`);

// the schedule, and a start by hand with no input, are the real run as before: also right after a try-out
for (const payload of [{ scheduledAt: '2026-12-23T17:30:00Z' }, {}]) {
  await run(RETRO, { tryOut: true });
  r = await run(RETRO, payload);
  same([r.outcome, r.rows, logRows().filter((x) => x.workflow === RETRO).map((x) => x.outcome), r.calls.at(-1).opts.thread.threadId], ['healthy', [], ['healthy'], 'daily'], 'a real run');
  if (r.model.brief.includes('try-out')) fail('a real run is told nothing of a try-out');
  same((await run(REPORT, payload)).outcome, 'skipped-weekday', 'and keeps its weekday');
}
console.log(JSON.stringify({ ok: true }));
});
"""

# The brief's own program, saved and run the way a helper is told to, in a made-up home.
HELPER = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
Date.prototype.getDay = () => 2;
const home = path.join(tmpRoot, 'linked');
const logs = path.join(home, '.local/state/agent-harness');
fs.mkdirSync(logs, { recursive: true });
fs.writeFileSync(path.join(logs, 'guard.jsonl'), JSON.stringify({ ts: new Date().toISOString(), action: 'refuse', rule: 'merge', reason: 'A PRIVATE SENTENCE' }) + '\n');
script.computer = (_name, opts) => {
  const file = path.join(home, 'count_days.py');
  execFileSync('bash', ['-c', `cat > '${file}' <<'END_OF_PROGRAM'\n${briefProgram(opts)}\nEND_OF_PROGRAM`]);
  const [json, check] = execFileSync('python3', ['-I', file, /count_days\.py (\d+)`/.exec(opts.brief)[1]], { encoding: 'utf8', env: { HOME: home, PATH: '/usr/local/bin:/usr/bin:/bin' } }).trim().split('\n');
  return { status: 'read', json, check: check.replace('CHECK ', ''), mistakes: [], why: '' };
};
script.reply = (_name, opts) => verdicts(opts, allClear());
const { result, calls } = await runAsync('steward-retro', {});
if (result.outcome !== 'healthy' || !result.summary.includes('Not read: none.') || !result.summary.includes('Not on that computer: agent-host (small-model checks, scheduled runs, landings, public-text checks, T3 runs, Claude session files)')) fail(JSON.stringify(result));
const brief = calls.find((c) => c.name === 'run-steward').opts.brief;
if (!brief.includes('"refused":{"merge":1}') || brief.includes('PRIVATE')) fail(brief);
console.log(JSON.stringify({ ok: true }));
});
"""

# The real review-intent on a request that is on disk, up to the end of the run. GitHub and the model are the only stand-ins.
JOURNEY = r"""
runScenario(async () => {
const [repo, record] = process.argv.slice(6);
const digest = path.basename(record, '.json');
fs.mkdirSync(path.join(tmpState, 'coordinator/intents'), { recursive: true });
fs.copyFileSync(record, path.join(tmpState, 'coordinator/intents', path.basename(record)));
process.env.STEWARD_HOSTNAME = 'omarchy';
process.env.AGENT_HARNESS_PROFILE = 'personal';
process.env.PATH = `${path.dirname(process.execPath)}:/usr/local/bin:/usr/bin:/bin`;
Date.prototype.getDay = () => 1;
script.reply = (_name, opts) => verdicts(opts, allClear());
standIn('review-intent', `exec python3 '${repo}/dot_local/bin/executable_review-intent' "$@"`);
const digests = [digest, 'b'.repeat(64)];
digests.forEach((d, i) => fs.writeFileSync(path.join(tmpRoot, `body-${i + 1}`), `What it does.\n\nPlane: ABC-12\nIntent: ${d}\n`));
standIn('gh', `[ "$1" = api ] && exec cat '${mergedPrsFile}'\nexec cat '${tmpRoot}'/body-"$3"`);
writeMergedPrs(mergedPr('cartwmic/dotfiles', 1, `Intent: ${digest}`, 5), mergedPr('cartwmic/dotfiles', 9, 'no request', 1));
let r = await runAsync('steward-retro-intent-replay', {});
same([r.result.outcome, r.result.summary], ['healthy', '1 checked.\nNothing new.\nOther PRs merged in the last 7 days, not checked: 1.\nThey name no approved request (1): cartwmic/dotfiles #9.'], 'the request is found');
if (!r.calls[0].opts.brief.includes('### cartwmic/dotfiles#1\n## Owner intent') || !r.calls[0].opts.brief.includes('> 1. Keep the tea warm.')) fail(`the model gets the owner's words: ${r.calls[0].opts.brief}`);
writeMergedPrs(...digests.map((d, i) => mergedPr('cartwmic/dotfiles', i + 1, `Intent: ${d}`, 5 + i)));
r = await runAsync('steward-retro-intent-replay', {});
if (r.result.outcome !== 'flagged' || !/^1 checked\. Picked but not checked \(1\): cartwmic\/dotfiles#2 \(exit 2: .*cannot be read/.test(r.result.summary)) fail(`the one with no request on disk: ${JSON.stringify(r.result)}`);
console.log(JSON.stringify({ ok: true }));
});
"""


class LookbackJobs(unittest.TestCase):
    def test_the_three_jobs_run_on_the_desktop_only_and_a_revert_moves_them_back(self):
        run_harness("lookback-hosts", HOSTS, extra=(json.dumps(list(LOOKBACK_JOBS)), json.dumps([*EXPECTED_STEWARDS, *LINK_RENEW])))

    def test_the_register_names_the_host_that_the_approvals_name(self):
        rows = APPROVALS.read_text()
        for agent in json.loads(REGISTER.read_text())["agents"]:
            for trigger in agent["triggers"]:
                if trigger["trigger"].startswith("workflow:"):
                    block = rows.split("\n  %s:\n" % trigger["approval_row"])[1]
                    hosts = block.split("    hosts: [")[1].split("]")[0].split(", ")
                    with self.subTest(agent=agent["name"], row=trigger["approval_row"]):
                        self.assertIn(agent["host"], hosts)

    def test_the_list_of_other_computers_and_that_a_broken_one_is_never_empty(self):
        run_harness("lookback-list", LIST)

    def test_the_daily_look_back_covers_the_listed_computers_and_is_no_all_clear_while_one_is_not_read(self):
        run_harness("lookback-computers", COMPUTERS)

    def test_a_try_out_is_the_same_run_and_nobody_is_told(self):
        run_harness("lookback-try-out", TRY_OUT)

    def test_the_program_in_the_brief_runs_on_the_other_computer_and_its_numbers_come_back(self):
        run_harness("lookback-helper", HELPER)

    def test_which_prs_the_monday_check_picks_and_what_it_says_about_the_rest(self):
        run_harness("lookback-rules", RULES)

    def test_a_monday_run_says_how_many_it_checked_and_never_reports_all_clear_over_none(self):
        run_harness("lookback-run", RUN)

    def test_a_monday_run_with_the_real_review_intent_and_a_request_on_disk(self):
        request = dict(repo="cartwmic/dotfiles", source="owner request", lines=["1. Keep the tea warm."], exclusions=[], plane="Plane: ABC-12", design="design: skipped reversible", exceptions=[])
        digest = hashlib.sha256(json.dumps(request, separators=(",", ":")).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            record = Path(td) / (digest + ".json")
            record.write_text(json.dumps(dict(request, sha256=digest, card="approved")))
            run_harness("lookback-journey", JOURNEY, extra=(str(REPO), str(record)))


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
