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
const RAN = { 'steward-retro-mistakes-report': ['healthy', 1], 'steward-retro-intent-replay': ['healthy', 1] };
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
// The report starts with what was read; the rest of its first part is the count.
const READ = 'Read: my-desk (this computer) and GitHub, which has the pull requests from every computer. No other computer is read for this check.\n';
const reportOf = (...args) => stewardsMod.replayReport('my-desk', ...args);
const count = (top) => { if (!top.startsWith(READ)) fail(`it starts with what was read: ${top}`); return top.slice(READ.length); };
const replayReport = (...args) => { const { replay, ...said } = reportOf(...args); return { ...said, top: count(said.top) }; };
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
same(replayReport([ok('o/a#3')], list(['o/a#3'])), { top: '1 checked.', rest: 'No other PR was merged in the last 7 days.', finding: '' }, 'all checked, and no other');
same(replayReport([ok('o/a#3')], list(['o/a#3'], ['o/b#9', 'o/a#2'], ['o/a#1', 'p/a#1'])), {
  top: '1 checked.',
  rest: 'Other PRs merged in the last 7 days, not checked: 4.\nThey name an approved request, but there are 10 newer ones (2): o/b #9; o/a #2.\nThey name no approved request (2): o/a #1; p/a #1.', finding: '',
}, 'PRs that were not picked are no finding, and each number is there with its repository');
same(replayReport([ok('o/a#3'), bad('p/a#3', 'exit 2: it is gone'), bad('o/b#1', 'it ran out of time')], list([])).top, '1 checked. Picked but not checked (2): p/a#3 (exit 2: it is gone); o/b#1 (it ran out of time).', 'a pass of one PR does not clear another with the same repository name');
same([replayReport([ok('o/a#3'), bad('o/a#4', 'x')], list([])).finding, replayReport([bad('o/a#4', 'x')], list([])).finding], ['1 of 2 merged PRs could not be checked against their approved request.', '1 of 1 merged PRs could not be checked against their approved request.'], 'a picked PR that could not be checked is a finding');
same(replayReport([bad('o/a#4', 'x')], list([])).top, '0 checked. Picked but not checked (1): o/a#4 (x).', 'none of the picked ones');
const none = replayReport([], list([], [], ['o/a#1']));
same([none.top, none.finding], ['0 checked: no PR merged in the last 7 days names an approved request.', 'No merged PR was checked against its approved request: none of the last 7 days names one.'], 'none picked is a finding');
same(replayReport([ok('o/a#3')], list(['o/a#3']), 7).rest, 'No other PR was merged in the last 7 days.\nGitHub counted 7 more merged PRs than it listed: their numbers are not known.', 'what GitHub left out is said');

// only a PR with a `Reviewed:` line counts
const three = reportOf([ok('o/a#1'), ok('o/a#12'), ok('p/a#1'), bad('o/b#1', 'x')], list([]));
const counted = (reply) => { const r = withVerdicts(three, reply); return [count(r.report.top), r.report.finding, r.reply]; };
same(counted('Reviewed: o/a#1\n- `Reviewed: o/a#12`\nReviewed: p/a#1\n\nNONE'), ['3 checked. Picked but not checked (1): o/b#1 (x).', '1 of 4 merged PRs could not be checked against their approved request.', 'NONE'], 'all three; the lines go');
same(counted('Reviewed: o/a#12\nPR o/a#1 departs'), ['1 checked. Picked but not checked (3): o/b#1 (x); o/a#1 (its reviewer gave no verdict); p/a#1 (its reviewer gave no verdict).', '3 of 4 merged PRs could not be checked against their approved request.', 'PR o/a#1 departs'], 'a number that only begins the same, the same number elsewhere and a mention in the text are no verdict');
same(withVerdicts(reportOf([ok('o/a#1')], list([])), 'Reviewed: o/a#1\nNONE').report.finding, '', 'all reviewed is no finding');
console.log(JSON.stringify({ ok: true }));
});
"""

# What a Monday run does with them: the report, the log and the message.
RUN = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
Date.prototype.getDay = () => 1;
const NAME = 'steward-retro-intent-replay';
replayStandIns();
const NEEDS = 'It needs you to find out why, and to get the missing part checked or accept the gap.';
const READ = 'Read: omarchy (this computer) and GitHub, which has the pull requests from every computer. No other computer is read for this check.';
const run = async (reply = allClear(), silent = []) => {
  for (const f of [path.join(tmpState, 'agent-ops', 'workflows.jsonl'), t3SendLog]) fs.rmSync(f, { force: true });
  asks.length = 0;
  script.reply = (_name, opts) => verdicts(opts, reply, silent);
  const r = await runAsync(NAME, {});
  const all = logRows().filter((x) => x.workflow === NAME && x.action === 'scheduled-run');
  same(all.map((x) => [x.outcome, x.read, x.not_read]), all.map((x) => [x.outcome, ['omarchy'], []]), 'every row names the computer that was read');
  const rows = all.filter((x) => x.outcome !== 'thread-saved');
  const messages = sends().map((m) => m.stdin);
  same([asks.length, messages.length], [0, r.result.outcome === 'healthy' ? 0 : 1], 'no card, and one message unless all is clear');
  // the message is the report, with the name of the run below its first two lines
  if (r.result.outcome === 'flagged') same(messages[0].split('\n').filter((line) => line !== `[${NAME} · ${r.runId}]`).join('\n'), r.result.summary, 'the whole report is in the message');
  return { ...r.result, opts: r.calls[0]?.opts, brief: r.calls[0]?.opts.brief, turns: r.calls.length, rows, messages };
};
const outcomes = (r) => r.rows.map((x) => x.outcome);

// 12 PRs name a request, 60 do not
const without = Array.from({ length: 60 }, (_, i) => mergedPr('o/b', 100 + i, 'no request', 1));
writeMergedPrs(...Array.from({ length: 12 }, (_, i) => mergedPr('o/a', i + 1, 'Intent: x', 20 - i)), ...without);
let r = await run();
same([r.outcome, r.turns, outcomes(r)], ['healthy', 1, ['healthy']], 'nothing departs: one row');
const numbers = (text) => [...text.matchAll(/#(\d+)/g)].map((m) => Number(m[1])).sort((a, b) => a - b);
const notChecked = [1, 2, ...without.map((pr) => pr.number)];
same([r.summary.split('\n').slice(0, 2), numbers(r.summary)], [[READ, '10 checked.'], notChecked], 'the report: what was read, how many were checked, and every number that was not');
same(r.rows[0].detail, r.summary, 'the whole report is in the log row');
for (const n of [3, 12]) if (!r.brief.includes(`### o/a#${n}\n## Owner intent of o/a#${n}`)) fail(`the model gets the block of PR ${n}: ${r.brief}`);
same([...r.brief.matchAll(/^### /gm)].length, 10, 'the model gets the ten picked PRs and no other');
same([r.opts.quiet, r.opts.timeout], ['30 minutes', '60 minutes'], 'one slow reviewer does not end the wait for the report');
// The page is the model's own: it is told to start it with the very line that starts the report. When GitHub cannot be read no model starts (below), so there is no page.
same([/Start the page with the first line of the check output, word for word/.test(r.brief), r.brief.split('Check output:\n')[1].split('\n')[0]], [true, r.summary.split('\n')[0]], 'the page starts with what was read');

// the model finds a departure: what it found and what that needs, then the report, which starts with what was read
r = await run('PR o/a#5 departs.\nDecide whether to revert it.\nPAGE-LINK');
same([r.outcome, outcomes(r)], ['flagged', ['flagged']], 'a departure is a finding');
same([r.summary.split('\n').slice(0, 5), numbers(r.summary)], [['PR o/a#5 departs.', 'Decide whether to revert it.', READ, '10 checked.', 'PAGE-LINK'], [...notChecked, 5].sort((a, b) => a - b)], 'the finding, what was read, the count, the rest, then the other numbers');
same(r.rows[0].detail, r.summary, 'the whole report is in the row of a finding too');

// a reviewer that gave no verdict, and a turn that ended before its reviewers: named by code, and a finding whatever status the model gives
r = await run(allClear('NONE'), ['o/a#5']);
same([r.outcome, r.summary.split('\n').slice(0, 4), /NONE/.test(r.summary)], ['flagged', ['1 of 10 merged PRs could not be checked against their approved request.', NEEDS, READ, '9 checked. Picked but not checked (1): o/a#5 (its reviewer gave no verdict).'], false], 'one reviewer fails');
const OWN = `10 of 10 merged PRs could not be checked against their approved request.\n${NEEDS}`;
const COUNT = '0 checked. Picked but not checked (10): o/a#12 (its reviewer gave no verdict); ';
for (const status of ['healthy', 'finding', 'could-not-finish']) {
  for (const text of ['', 'The reviewers are running; I will report when they end.']) {
    r = await run({ status, text }, Array.from({ length: 12 }, (_, i) => `o/a#${i + 1}`));
    // the model's words come first only when it says that they are a finding
    same([r.outcome, r.summary.startsWith(`${status === 'finding' && text ? text : OWN}\n${READ}\n${COUNT}`), r.summary.includes(text)], ['flagged', true, true], `the turn ends early: ${status} ${text}`);
  }
}
r = await run({ status: 'could-not-finish', text: 'shartifacts does not answer' });
same([r.outcome, outcomes(r), r.summary.split('\n').slice(0, 3)], ['incomplete', ['incomplete'], [READ, '10 checked.', 'shartifacts does not answer']], 'every verdict is there, and the page is not');

// one of the ten cannot be checked: named with the reason, no all-clear, and the model gets only the nine others
standIn('review-intent', 'case "$2" in o/a#7) echo "review-intent: a warning first" >&2; echo "review-intent: the request is gone" >&2; exit 2;; esac; echo "## Owner intent of $2"');
r = await run();
same([r.outcome, r.summary.split('\n').slice(0, 4)], ['flagged', ['1 of 10 merged PRs could not be checked against their approved request.', NEEDS, READ, '9 checked. Picked but not checked (1): o/a#7 (exit 2: review-intent: a warning first review-intent: the request is gone).']], 'one of ten fails: a finding, though the model found nothing');
if (r.brief.includes('### o/a#7') || !r.messages[0].includes('o/a#7')) fail(`PR 7 goes to the coordinator, not to the model: ${r.messages[0]}`);
r = await run('PR o/a#5 departs');
same([r.summary.split('\n')[0], r.summary.includes('o/a#7 (exit 2')], ['PR o/a#5 departs', true], 'a departure of another one stands first, and the gap is still told');

// nothing could be checked, in three ways: no model starts, no all-clear, a message
standIn('review-intent', 'echo "review-intent: no" >&2; exit 2');
const nothing = async (what, found, count, read = READ) => {
  r = await run();
  same([r.outcome, r.turns, outcomes(r)], ['flagged', 0, ['flagged']], what);
  if (!r.summary.startsWith(`${found}\n${NEEDS}\n${read}\n${count}`)) fail(`${what}: ${r.summary}`);
};
await nothing('every picked PR fails', '10 of 10 merged PRs could not be checked against their approved request.', '0 checked. Picked but not checked (10): o/a#12 (exit 2: review-intent: no); o/a#11');
standIn('review-intent', 'echo "## Owner intent of $2"');
writeMergedPrs(...without);
await nothing('no PR names a request', 'No merged PR was checked against its approved request: none of the last 7 days names one.', '0 checked: no PR merged in the last 7 days names an approved request.');
same(numbers(r.rows[0].detail), without.map((pr) => pr.number), 'the numbers are in the log row');
const NO_LIST = "No merged PR was checked against its approved request: GitHub's list of them could not be read.";
const UNREAD = READ.replace(' and GitHub', '. Not read: GitHub');
standIn('gh', 'echo "HTTP 503" >&2; exit 1');
await nothing('GitHub fails', NO_LIST, '0 checked: the list of merged PRs could not be read (exit 1: HTTP 503).', UNREAD);
standIn('gh', 'echo "<html>"');
await nothing('GitHub answers something else', NO_LIST, '0 checked: the list of merged PRs could not be read (', UNREAD);

// the model fails: that row names the computer too (run() looks at every row)
replayStandIns();
writeMergedPrs(mergedPr('o/a', 1, 'Intent: x', 1));
script.fails = (name) => (name.startsWith('run-steward') ? 'it broke' : null);
r = await run();
same([r.outcome, outcomes(r)], ['failed', ['turn-failed']], 'the model fails');
script.fails = () => null;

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
const { linkedComputers, numberedReport } = lookBack;
const draft = 'Saw 94 failures.\nFix: keep logs, and retire backups.\nFix: retire backups, then retry.';
const numbered = numberedReport(draft);
const apply = matches => numbered.apply(matches, ['2026-01-02 ref']);
const pick = (clause, mixed = 0) => ({clause, answer: 1, mixed});
same(apply([pick(4), pick(3)]).text, 'Saw 94 failures.\nFix: keep logs.\nFix: retry.', 'same proposal twice without losing independent advice');
same(apply([pick(3)]).text, draft.replace(', and retire backups', ''), 'only the selected occurrence');
same(apply([]).text, draft, 'no change');
for (const bad of [pick(0), pick(2.5), pick(6), pick(3), pick(1, 2), {...pick(1), answer: 2}]) {
  same(apply([pick(3), bad]), null, 'invalid or repeated selection');
}
same(apply([pick(1)]).text, draft.replace('failures.', 'failures. [declined on 2026-01-02]'), 'never cut observations');
const mixed = 'Fix: retire backups while preserving the error log.';
same(numberedReport(mixed).apply([pick(1, 1)], ['2026-01-02 ref']).text, 'Fix: retire backups while preserving the error log [declined on 2026-01-02].', 'mixed advice stays marked');
const { scheduledDayOf } = stewardsMod;
same(scheduledDayOf({ scheduledAt: '2027-01-01T15:30:00Z' }), '2027-01-01', 'scheduled ISO timestamp extracts scheduled day');
same(scheduledDayOf({ scheduledAt: '2026-12-30T15:30:00.123Z' }), '2026-12-30', 'delayed run uses scheduledAt date, not wall clock');
same(scheduledDayOf({ scheduledAt: '2027-01-01' }), '2027-01-01', 'date-only scheduledAt extracts day');
for (const bad of [{}, { scheduledAt: '' }, { scheduledAt: 123 }, { scheduledAt: '2027-02-30T15:30:00Z' }, { scheduledAt: '2027-01-01Tnot-a-time' }, { scheduledAt: '2027-01-01 garbage' }]) {
  same(scheduledDayOf(bad), null, `reject invalid scheduledAt: ${JSON.stringify(bad)}`);
}
const row = (name, more = {}) => JSON.stringify({ id: `id-${name}`, name, folder: '/f', ...more });
const read = (text) => { try { return linkedComputers(text).map((c) => c.name); } catch (err) { return err.message; } };
const list = (...rows) => `version: 1\nlook_back_computers:\n${rows.map((r) => `  - ${r}\n`).join('')}schedules:\n  a:\n    enabled: true\n`;
same(read(fs.readFileSync(approvalsPath, 'utf8')), ['agent-host', 'budget-steward', 'homelab-steward'], 'the shipped list');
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
const cfg = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
const shipped = fs.readFileSync(cfg, 'utf8');
const setList = (text) => fs.writeFileSync(cfg, shipped.replace(/look_back_computers:\n(  - .*\n)+/, text));
const day = (n) => { Date.prototype.getDay = () => n; };
const NEEDS = 'It needs you to find out why, and to get the missing part checked or accept the gap.';
const answer = (answers) => { script.computer = (name, opts) => (answers[name] ?? computerRead)(opts); };
const THREE = ['agent-host', 'budget-steward', 'homelab-steward'];
const ALL_READ = 'Read: omarchy (this computer), agent-host, budget-steward, homelab-steward. Not read: none.';
const mistakes = Array.from({ length: 8 }, (_, i) => ({ what: `pattern ${i + 1}`, count: 9 - i, recent: i === 6, where: 'guard.jsonl', fix: 'do\nthis' }));

// the page of repeated failures + daily/Monday retro synthesis: the helpers read 7-day counts AND repeated mistakes; Monday or news/remote-mistakes wakes the model with the page URL, while a quiet non-Monday stays precheck-quiet
fs.writeFileSync(cfg, shipped);
day(1);
const args = path.join(tmpRoot, 'report-args.json');
const URL_LINE = 'https://shartifacts.example/a/1';
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report', `python3 -c 'import json, sys; json.dump(sys.argv[1:], open("${args}", "w"))' "$@"\necho ${URL_LINE}`);
const casesRan = path.join(tmpRoot, 'cases-ran');
process.env.STEWARD_AGENT_CASES_BIN = fakeBin('agent-cases', `echo "$*" >> '${casesRan}'`);
const REPORT = 'steward-retro-mistakes-report';
script.reply = () => allClear();
const report = async (keep, runId, payload = {}) => {
  for (const f of [...(keep ? [] : [path.join(tmpState, 'agent-ops', 'workflows.jsonl')]), t3SendLog]) fs.rmSync(f, { force: true });
  const { result, calls } = await runAsync(REPORT, payload, runId);
  const [, computers, , others] = JSON.parse(fs.readFileSync(args, 'utf8'));
  return { ...result, calls, model: calls.find((c) => !c.opts.environment), computers, others: JSON.parse(others), rows: logRows().filter((x) => x.workflow === REPORT && x.action === 'scheduled-run'), messages: sends().length };
};
answer({ 'read-agent-host': (o) => computerRead(o, { refused: { merge: 2 }, missing: ['landings'] }, mistakes) });
let r = await report();
same([r.outcome, r.messages, r.computers, Boolean(r.model)], ['healthy', 0, ALL_READ, true], 'Monday wakes the model with the page and remote readings');
if (!r.model.opts.brief.includes("pattern 7 (recent")) fail("the daily reader lost the recent label");
for (const c of r.calls.filter(c => c.opts.environment)) if (!c.opts.brief.includes("prioritizing mistakes that repeated in the last 24 hours") || !c.opts.brief.includes("Set recent to true")) fail("helper was not asked for recent repeats");
if (!r.model.opts.brief.includes('pattern 7') || r.model.opts.brief.includes('pattern 6')) fail('six older repeats hid a new repeat');
same(r.calls.filter((c) => c.opts.environment).map((c) => c.name), THREE.map((n) => `read-${n}`), 'three linked computer helpers');
for (const { opts } of r.calls.filter((c) => c.opts.environment)) same(opts.brief.split('\n')[1], 'Job: checks', 'a linked helper');
for (const { opts } of r.calls.filter((c) => c.opts.environment)) if (!opts.brief.includes('count_days.py 7`') || !opts.brief.includes('mistakes that repeat') || opts.brief.includes('Leave `mistakes` empty')) fail(`counts of 7 days AND repeated mistakes: ${opts.brief.slice(0, 1500)}`);
if (!r.model.opts.brief.includes(`Page of repeated failures: ${URL_LINE}`) || !r.model.opts.brief.includes('weekly retro') || !r.model.opts.brief.includes('pattern 1')) fail(`Monday brief must include page URL, weekly retro and remote mistakes: ${r.model.opts.brief}`);
same([r.others.map((o) => Object.keys(o)), r.others[0].counts.refused], [THREE.map(() => ['name', 'counts']), { merge: 2 }], 'the numbers for the tables, and no words of a helper');
same(r.rows.filter((x) => x.outcome === 'precheck-wake').map((x) => [x.outcome, x.detail, x.read, x.not_read]), [['precheck-wake', URL_LINE, ['omarchy', ...THREE], []]], 'precheck-wake row logs page URL and computers');
// Tuesday with no news and no remote mistakes: STILL wakes the daily retro model (local session corrections and closeout notes are never skipped)
day(2);
answer({});
r = await report();
same([r.outcome, r.messages, Boolean(r.model), r.model.opts.brief.includes(`Page of repeated failures: ${URL_LINE}`), r.model.opts.brief.includes('weekly retro')], ['healthy', 0, true, true, false], 'Tuesday with no news or remote mistakes still wakes daily retro');
// Tuesday with remote mistakes: wakes the model for daily retro synthesis with remote mistakes in brief
answer({ 'read-agent-host': (o) => computerRead(o, { refused: { merge: 2 }, missing: ['landings'] }, mistakes) });
r = await report();
same([r.outcome, Boolean(r.model), r.model.opts.brief.includes(`Page of repeated failures: ${URL_LINE}`), r.model.opts.brief.includes('weekly retro')], ['healthy', true, true, false], 'Tuesday with remote mistakes wakes daily retro (without Monday weekly task)');
answer({});
day(1);
const plainBin = process.env.STEWARD_MISTAKES_REPORT_BIN;
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report-todo', `'${plainBin}' "$@" >/dev/null\necho 'todo: “A” (WORK-1) fell.'\necho 'todo: Next to repair: “B” (WORK-2).'\necho 'state: {"WORK-1": "live", "nobody has": "WORK-2"}'\necho ${URL_LINE}`);
r = await report();
const told = 'Failures that repeat: “A” (WORK-1) fell. Next to repair: “B” (WORK-2).\nIt needs you to finish, repeat or start repairs as your playbook says, without asking the owner.';
same([r.outcome, r.messages, Boolean(r.model), r.summary.startsWith(told), r.summary.includes(URL_LINE)], ['flagged', 1, true, true, true], 'what to do with the failures is told and the model wakes with the report context');
if (!sends().at(-1).stdin.startsWith(told)) fail(`the Coordinator reads it first: ${sends().at(-1).stdin}`);
same(r.rows.map((x) => [x.outcome, x.detail])[0], ['precheck-wake', URL_LINE], 'the row with the page address stays');
same(fs.readFileSync(casesRan, 'utf8'), 'run --all-models --daily\n'.repeat(4), 'each morning starts the cases that have no answer yet');
day(2);
r = await report();
same([r.outcome, Boolean(r.model), fs.readFileSync(casesRan, 'utf8')], ['flagged', true, 'run --all-models --daily\n'.repeat(5)], 'on Tuesday with todo news the page comes, starts cases, and wakes the model');
day(1);
const goodCases = process.env.STEWARD_AGENT_CASES_BIN;
process.env.STEWARD_AGENT_CASES_BIN = fakeBin('agent-cases-broken', 'echo "Not tried: lead" >&2; exit 1');
r = await report();
same([r.outcome, r.summary.startsWith(told) && r.summary.includes("\nSome agents' cases have no result: Not tried: lead\n"), r.summary.includes(URL_LINE)], ['flagged', true, true], 'a start that fails is told, and the page still comes');
process.env.STEWARD_AGENT_CASES_BIN = goodCases;
day(2);
fs.writeFileSync(path.join(tmpState, 'agent-ops', 'agent-cases-off'), '');
r = await report();
same([r.outcome, r.messages, Boolean(r.model), fs.readFileSync(casesRan, 'utf8')], ['healthy', 0, true, 'run --all-models --daily\n'.repeat(5)], 'switched off on a non-Monday: no cases run, daily retro still wakes');
fs.rmSync(path.join(tmpState, 'agent-ops', 'agent-cases-off'));
process.env.STEWARD_MISTAKES_REPORT_BIN = plainBin;
script.fails = (name) => (name === 'read-homelab-steward' ? 'it is off' : null);
r = await report();
same([r.outcome, r.summary.split('\n').slice(0, 4), r.messages, r.others[2]], ['flagged', ['This look back is not complete: homelab-steward could not be read.', NEEDS, 'Read: omarchy (this computer), agent-host, budget-steward. Not read: homelab-steward (it is off).', URL_LINE], 1, { name: 'homelab-steward', notRead: 'it is off' }], 'one not read: a finding, with the page');
same(r.rows.map((x) => [x.outcome, x.not_read]).slice(0, 2), [['precheck-wake', ['homelab-steward']], ['flagged', ['homelab-steward']]], 'the row with the page address stays');
r = await report(true);
same([r.outcome, r.messages, r.rows.at(-1).not_read], ['healthy', 0, ['homelab-steward']], 'the same the next day: its row has it, and nobody is told again');
script.fails = () => null;
r = await report(true);
same([r.outcome, r.messages], ['healthy', 0], 'all read again');
script.fails = (name) => (name === 'read-homelab-steward' ? 'it is off' : null);
same((await report(true)).messages, 1, 'and told anew when it happens again');
script.fails = () => null;

const wfFile = path.join(tmpState, 'agent-ops', 'workflows.jsonl');
// Every day: the Coordinator hears only what is another than in the last message that arrived.
day(3);
answer({});
await report();
const said = path.join(tmpRoot, 'said');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report-daily', `'${plainBin}' "$@" >/dev/null\ncat '${said}'\necho ${URL_LINE}`);
const page = async (steps) => { fs.writeFileSync(said, steps ? `todo: do it\nstate: ${JSON.stringify(steps)}\n` : ''); return (await report(true)).messages; };
const live = { 'W-1': 'live', 'nobody has': 'W-2' }, ready = { ...live, 'W-1': 'can be finished' };
same([await page({ ...live, 'W-1': 'no case' }), await page({ ...live, 'W-1': 'no case' })], [1, 0], 'two days with the same failures in work: one message, on the first day');
same([await page(live), await page(live)], [1, 0], 'the repair went live');
same([await page({ 'W-1': '?', 'nobody has': '?' }), await page(null), await page({ ...live, 'W-2': '?' }), await page(live)], [0, 0, 0, 0], 'what could not be read is no change, also an item that was never told');
same([await page(ready), await page(ready)], [1, 0], 'ready to close: told that day');
same([await page({ ...ready, 'W-1': 'not rarer' }), await page({ 'nobody has': 'W-2' })], [1, 1], 'it did not help, and it left the list');
fs.writeFileSync(path.join(tmpState, 'agent-ops', 'agent-cases-off'), '');
same(await page(live), 0, 'switched off');
fs.rmSync(path.join(tmpState, 'agent-ops', 'agent-cases-off'));
same([await page(live), await page(live)], [1, 0], 'switched on again: what came in between is told');
await page(ready);
fs.writeFileSync(wfFile, fs.readFileSync(wfFile, 'utf8').split('\n').slice(0, -2).join('\n') + '\n');
same([await page(ready), await page(ready)], [1, 0], 'a message of which nothing says that it was sent is sent the next day');
script.fails = (name) => (name === 'read-homelab-steward' ? 'it is off' : null);
process.env.STEWARD_AGENT_CASES_BIN = fakeBin('agent-cases-broken-2', 'echo "Not tried: lead" >&2; exit 1');
day(1);
same(await page(ready), 1, 'a computer is off and cases did not start');
day(2);
same(await page(ready), 0, 'on Tuesday both faults persist');
process.env.STEWARD_AGENT_CASES_BIN = goodCases;
script.fails = (name) => (['read-homelab-steward', 'read-agent-host'].includes(name) ? 'it is off' : null);
same(await page(ready), 1, 'another one is off');
script.fails = (name) => (name === 'read-homelab-steward' ? 'it is off' : null);
same(await page(ready), 0, 'and is back');
script.fails = () => null;
answer({ 'read-agent-host': (o) => computerRead(o, { refused: {}, missing: ['landings'] }, []) });
same(await page(ready), 0, 'a log that this computer never had is no gap');
answer({ 'read-agent-host': (o) => computerRead(o, { refused: {}, failed: { landings: 'locked' } }, []) });
same([await page(ready), await page(ready)], [1, 0], 'a log that is there and cannot be read, with every computer on');
answer({});
script.fails = () => null;
process.env.STEWARD_AGENT_CASES_BIN = goodCases;
const broken = async (items) => { process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report-down', `echo "${items} items got no class (signed out)" >&2; exit 1`); return report(true); };
process.env.STEWARD_AGENT_CASES_BIN = fakeBin('agent-cases-also-broken', 'echo "Not tried: lead" >&2; exit 1');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin("report-with-repair", "echo 'todo: repair W-7'; exit 1");
const bothDown = await report(true);
if (!sends().at(-1).stdin.includes("repair W-7")) fail("publication lost a known repair");
same([bothDown.outcome, bothDown.messages, bothDown.summary.includes("Not tried: lead")], ["flagged", 1, true], 'publication failure preserves case failure');
process.env.STEWARD_AGENT_CASES_BIN = goodCases;
const down = [await broken(130), await broken(190)];
same(down.map((x) => [x.outcome, x.messages, Boolean(x.model), x.model.opts.brief.includes('Page of repeated failures failed:')]), [['healthy', 0, true, true], ['healthy', 0, true, true]], 'a day without a page logs precheck-failed and still wakes daily retro with the error note');
if (!down[1].rows.some((x) => x.outcome === 'precheck-failed')) fail('precheck-failed row must still be logged for the watchdog');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report-daily', `'${plainBin}' "$@" >/dev/null\ncat '${said}'\necho ${URL_LINE}`);
same(await page(ready), 0, 'it works again, and nothing else changed');


const beforeMissing = process.env.STEWARD_MISTAKES_REPORT_BIN;
const normalSampler = process.env.STEWARD_AGENT_CHECK_BIN;
day(1);
process.env.STEWARD_MISTAKES_REPORT_BIN = path.join(tmpRoot, "missing-report");
process.env.STEWARD_AGENT_CHECK_BIN = fakeBin("failed-week", "echo week-failed >&2; exit 1");
const noReport = await report(true);
if (noReport.outcome !== "flagged" || !sends().at(-1).stdin.includes("week-failed")) fail("missing report skipped weekly check");
process.env.STEWARD_MISTAKES_REPORT_BIN = beforeMissing;
process.env.STEWARD_AGENT_CHECK_BIN = normalSampler;
const nextNews = { ...ready, 'W-3': 'started' };
script.fails = (name) => (name.startsWith('run-steward') ? 'turn timed out' : null);
fs.writeFileSync(said, `todo: repair W-3\nstate: ${JSON.stringify(nextNews)}\n`);
const savedSampler = process.env.STEWARD_AGENT_CHECK_BIN;
day(1);
process.env.STEWARD_AGENT_CHECK_BIN = fakeBin("sampler-failure", "echo sampling-failed >&2; exit 2");
answer({ 'read-agent-host': (o) => computerRead(o, {}, [{what: "remote failure", count: 3, where: "build", fix: "restore build"}]) });
const failedRun = await report(true);
if (!sends().at(-1).stdin.includes("remote failure") || !sends().at(-1).stdin.includes("restore build")) fail("timed-out summary lost remote repair");
answer({});
if (!sends().at(-1).stdin.includes("sampling-failed")) fail("failed model lost weekly check failure");
process.env.STEWARD_AGENT_CHECK_BIN = savedSampler;
day(3);
same([failedRun.outcome, failedRun.messages], ['flagged', 1], 'pending news goes out despite a failed turn');
if (!sends().at(-1).stdin.includes('repair W-3') || !sends().at(-1).stdin.includes('turn timed out')) fail('tell both the news and the failure');
script.fails = () => null;
const recoveredRun = await report(true);
same([recoveredRun.outcome, recoveredRun.messages], ['healthy', 0], 'the prior message already contained the repair');
same(await page(nextNews), 0, 'once delivered as flagged, the same news is not sent a second time');

// could-not-finish with pending news preserves the model explanation alongside the news
const incompleteNews = { ...nextNews, 'W-4': 'live' };
script.reply = () => ({ status: 'could-not-finish', text: 'local logs locked' });
fs.writeFileSync(said, `todo: repair W-4\nstate: ${JSON.stringify(incompleteNews)}\n`);
answer({ "read-agent-host": (o) => computerRead(o, {}, [{what: "remote failure", count: 3, where: "build", fix: "restore build"}]) });
const partialRun = await report(true);
if (!sends().at(-1).stdin.includes("restore build")) fail("incomplete summary lost remote repair");
answer({});
same([partialRun.outcome, partialRun.messages, partialRun.summary.includes('repair W-4'), partialRun.summary.includes('local logs locked')], ['flagged', 1, true, true], 'could-not-finish preserves its explanation alongside pending news');
const record = path.join(os.homedir(), '.local/share/coordinator-workspace/owner-calls.md');
fs.mkdirSync(path.dirname(record), {recursive:true});
const baseDecisions = 'unrelated private entry\n  Daily decision 2026-01-02 Keep backups.\n';
fs.writeFileSync(record, baseDecisions);
const claimPath = day => path.join(tmpState, 'mistakes-report', `daily-match-${day}`);
const UNCHECKED = 'Not checked today against proposals he already turned down.';
const UNCHECKED_TAIL = `\n\n${UNCHECKED}`;
const text = 'Three faults.\nFix: retry, and retire backups.';
script.reply = () => ({ status: 'finding', text });
const unscheduled = await report(true, "manual-empty");
same(unscheduled.calls.filter(c => c.name === 'match-proposals').length, 0, 'unscheduled manual run makes no match-proposals call');
if (!unscheduled.rows.some(x => x.outcome === 'flagged' && x.run === 'manual-empty' && x.proposals_unchecked === 'unscheduled run')) fail('unscheduled manual run must log reason');
if (!sends().at(-1).stdin.includes('retire backups') || !sends().at(-1).stdin.includes(UNCHECKED) || !unscheduled.summary.includes(text)) fail('unscheduled manual run delivers unmatched report with notice');

const cases = [
  ['2027-01-01', 'Lost 94 events.\nFix: log failures, and retire backups.\n\n1. Keep the counts. Fix: retire backups, then retry.',
   [', and retire backups', 'retire backups, then ']],
  ['2027-01-02', text, [', and retire backups']],
];
let textMatches = [];
let expectedTextBody = '';
for (const [schedDay, draft, removals] of cases) {
  fs.writeFileSync(record, baseDecisions);
  script.reply = () => ({ status: 'finding', text: draft });
  const original = await report(true, "same-run");
  if (!original.summary.endsWith(UNCHECKED_TAIL) || !sends().at(-1).stdin.endsWith(UNCHECKED_TAIL)) fail('unmatched baseline must carry unchecked notice');
  const rawSummary = original.summary.slice(0, -UNCHECKED_TAIL.length);
  const delivered = sends().at(-1).stdin.slice(0, -UNCHECKED_TAIL.length);
  const numbered = lookBack.numberedReport(rawSummary);
  const matches = [...numbered.brief.matchAll(/\[(\d+)\] retire backups/g)].map(m => ({clause: Number(m[1]), answer: 1, mixed: 0}));
  same(matches.length, removals.length, 'number each proposal');
  script.suspendAt = name => name === 'match-proposals';
  const suspended = await runUntilSuspended(REPORT, { scheduledAt: `${schedDay}T15:30:00Z` });
  script.suspendAt = null;
  same(suspended.suspended, true, 'scheduled run suspends at match-proposals');
  same(fs.readFileSync(claimPath(schedDay), 'utf8').trim(), suspended.runId, 'pass 1 claims the scheduled day with its own run id');
  const pass1Matchers = suspended.calls.filter(c => c.name === 'match-proposals' && !c.replayed);
  same(pass1Matchers.length, 1, 'pass 1 dispatches one live match-proposals call');
  const matcher = pass1Matchers[0];
  if (!matcher || matcher.opts.environment || !matcher.opts.brief.endsWith(numbered.brief) || !matcher.opts.brief.includes('1 2026-01-02 Keep backups.')) fail('match one finished report locally with dated decisions on pass 1');
  const pass1Journal = { ...script.journal };
  const pass1Agents = { ...script.agentOutcomes };
  const completedMatch = { outcome: 'done', value: decodeReply(matcher.opts.returns, { matches }, 'reply') };
  script.replayJournal = pass1Journal;
  script.agentReplay = { ...pass1Agents, 'match-proposals': completedMatch };
  const filtered = await report(true, suspended.runId, { scheduledAt: `${schedDay}T15:30:00Z` });
  script.replayJournal = null;
  script.agentReplay = null;
  if (JSON.stringify(script.journal).includes('Keep backups.')) fail('private decision text in the workflow journal');
  const [mark0] = script.journal['log-flagged'].matched;
  if (!mark0 || !mark0.decision.startsWith('2026-01-02 ')) fail('dated pointer missing');
  const marks = matches.map(({clause}) => ({clause, proposal: 'retire backups', decision: mark0.decision}));
  same(script.journal['log-flagged'].matched, marks, 'dated marks stay in the private run');
  const allCalls = [...suspended.calls, ...filtered.calls];
  same(allCalls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 1, 'scheduled daily run dispatches match-proposals once across both passes');
  same(filtered.calls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 0, 'pass 2 makes no new live match-proposals call');
  same(filtered.calls.filter(c => c.name === 'match-proposals' && c.replayed).length, 1, 'pass 2 replays the completed match-proposals selection');
  if (allCalls.some(c => c.opts.brief.includes('unrelated private entry') || (c.name !== 'match-proposals' && c.opts.brief.includes('Keep backups.')))) fail('private record leaked');
  const expected = body => removals.reduce((result, cut) => result.replace(cut, ''), body);
  const expectedBody = expected(rawSummary);
  if (draft === text) { textMatches = matches; expectedTextBody = expectedBody; }
  same(filtered.summary, expectedBody, 'no other changes in the returned summary');
  if (filtered.summary.includes(UNCHECKED) || sends().at(-1).stdin.includes(UNCHECKED)) fail('matched report must not carry unchecked notice');
  const appended = filtered.rows.slice(original.rows.length).filter(row => row.outcome === 'flagged');
  same(appended.map(row => row.detail), [expectedBody], 'one complete filtered report appended to the log');
  const expectedDelivered = expected(delivered).replace(`[${REPORT} · same-run]`, `[${REPORT} · ${suspended.runId}]`);
  same(sends().at(-1).stdin, expectedDelivered, 'no other changes in delivery');
  fs.writeFileSync(record, baseDecisions + '  Daily decision 2026-01-03 New rule.\n');
  const savedJournal = { ...pass1Journal, ...script.journal };
  delete savedJournal['notify-run-end'];
  script.replayJournal = savedJournal;
  script.agentReplay = { ...pass1Agents, 'match-proposals': completedMatch, ...script.agentOutcomes };
  const resumed = await report(true, suspended.runId, { scheduledAt: `${schedDay}T15:30:00Z` });
  script.replayJournal = null;
  script.agentReplay = null;
  same(resumed.calls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 0, 'resumed run makes no live match-proposals call');
  same(resumed.summary, expectedBody, 'resumed run preserves the stored filtered report');
  same(sends().at(-1).stdin, expectedDelivered, 'resumed run delivers exact stored filtered report even after decision edit');
  if (sends().at(-1).stdin.includes(UNCHECKED)) fail('resumed matched report must not carry unchecked notice');
}
fs.writeFileSync(record, baseDecisions);
script.reply = () => ({ status: 'finding', text });
const sameDayRepeat = await report(true, "repeat-run", { scheduledAt: "2027-01-01T23:55:00Z" });
same(sameDayRepeat.calls.filter(c => c.name === 'match-proposals').length, 0, 'second run on same scheduled day makes no match-proposals call');
const repeatFlagged = sameDayRepeat.rows.filter(x => x.outcome === 'flagged' && x.run === 'repeat-run');
same(repeatFlagged.map(x => x.proposals_unchecked), ['already attempted today'], 'same-day repeat must log already attempted today on its own row');
if (!sends().at(-1).stdin.includes('retire backups') || !sends().at(-1).stdin.includes(UNCHECKED) || !sameDayRepeat.summary.includes(text)) fail('same-day repeat delivers unmatched report with notice');

fs.mkdirSync(path.dirname(claimPath('2027-01-03')), { recursive: true });
fs.writeFileSync(claimPath('2027-01-03'), 'crashed-run\n');
script.agentReplay = { 'match-proposals': { outcome: 'done', value: { matches: textMatches } } };
const afterCrash = await report(true, "crashed-run", { scheduledAt: "2027-01-03T15:30:00Z" });
script.agentReplay = null;
same(afterCrash.calls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 0, 'post-crash resume makes no live match-proposals call');
same(afterCrash.calls.filter(c => c.name === 'match-proposals' && c.replayed).length, 1, 'post-crash resume replays the saved match-proposals selection');
const crashFlagged = afterCrash.rows.slice(sameDayRepeat.rows.length).filter(x => x.outcome === 'flagged' && x.run === 'crashed-run');
same(crashFlagged.map(x => [x.proposals_unchecked, x.detail]), [[undefined, expectedTextBody]], 'post-crash resume applies saved selection without unchecked reason');
if (sends().at(-1).stdin.includes('retire backups') || sends().at(-1).stdin.includes(UNCHECKED) || afterCrash.summary !== expectedTextBody) fail('post-crash resume delivers filtered report without notice');

fs.writeFileSync(claimPath('2027-01-07'), '');
const emptyClaim = await report(true, "empty-claim-run", { scheduledAt: "2027-01-07T15:30:00Z" });
same(emptyClaim.calls.filter(c => c.name === 'match-proposals').length, 0, 'empty claim file blocks matching');
const emptyClaimFlagged = emptyClaim.rows.slice(afterCrash.rows.length).filter(x => x.outcome === 'flagged' && x.run === 'empty-claim-run');
same(emptyClaimFlagged.map(x => x.proposals_unchecked), ['already attempted today'], 'empty claim file logs already attempted today');
if (!sends().at(-1).stdin.includes('retire backups') || !sends().at(-1).stdin.includes(UNCHECKED)) fail('empty claim file delivers unmatched report with notice');

const mixedDraft = 'Three faults.\nFix: keep logs and retire backups.';
script.reply = () => ({ status: 'finding', text: mixedDraft });
fs.writeFileSync(record, baseDecisions);
script.suspendAt = name => name === 'match-proposals';
const midEditPass1 = await runUntilSuspended(REPORT, { scheduledAt: '2027-01-08T15:30:00Z' });
script.suspendAt = null;
same(midEditPass1.suspended, true, 'mid-call edit run suspends at match-proposals');
const midEditMatchers = midEditPass1.calls.filter(c => c.name === 'match-proposals' && !c.replayed);
same(midEditMatchers.length, 1, 'mid-call edit pass 1 dispatches one live match-proposals call');
const midEditMatcher = midEditMatchers[0];
const mixedClause = Number(/\[(\d+)\] keep logs and retire backups/.exec(lookBack.numberedReport(mixedDraft).brief)[1]);
if (midEditMatcher.opts.environment || !midEditMatcher.opts.brief.includes('1 2026-01-02 Keep backups.') || !midEditMatcher.opts.brief.includes(`[${mixedClause}] keep logs and retire backups`) || midEditMatcher.opts.brief.includes('unrelated private entry')) fail('mid-call edit pass 1 must send dated decisions and numbered report locally');
const midEditJournal = { ...script.journal };
const midEditAgents = { ...script.agentOutcomes };
if (JSON.stringify(midEditJournal).includes('Keep backups.')) fail('match-decision-refs must not store private decision text');
same(midEditJournal['match-decision-refs'].status, 'ok', 'pass 1 journals decision ref snapshot');
fs.writeFileSync(record, '  Daily decision 2026-01-01 Different rule.\n' + baseDecisions);
script.replayJournal = midEditJournal;
script.agentReplay = { ...midEditAgents, 'match-proposals': { outcome: 'done', value: decodeReply(midEditMatcher.opts.returns, { matches: [{ clause: mixedClause, answer: 1, mixed: 1 }] }, 'reply') } };
const midEditPass2 = await report(true, midEditPass1.runId, { scheduledAt: '2027-01-08T15:30:00Z' });
script.replayJournal = null;
script.agentReplay = null;
same([...midEditPass1.calls, ...midEditPass2.calls].filter(c => c.name === 'match-proposals' && !c.replayed).length, 1, 'mid-call edit dispatches match-proposals once across both passes');
same(midEditPass2.calls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 0, 'mid-call edit replay makes no live match-proposals call');
same(midEditPass2.calls.filter(c => c.name === 'match-proposals' && c.replayed).length, 1, 'mid-call edit replay uses saved match-proposals selection');
if (!midEditPass2.summary.includes('keep logs and retire backups [declined on 2026-01-02]') || midEditPass2.summary.includes('2026-01-01') || midEditPass2.summary.includes(UNCHECKED)) fail('mid-call edit replay must keep pass 1 declined date');
if (!sends().at(-1).stdin.includes('keep logs and retire backups [declined on 2026-01-02]') || sends().at(-1).stdin.includes('2026-01-01') || sends().at(-1).stdin.includes(UNCHECKED)) fail('mid-call edit delivery must keep pass 1 declined date');
same(script.journal['log-flagged'].matched[0].decision, midEditJournal['match-decision-refs'].refs[0], 'mid-call edit replay logs pass 1 decision ref');

script.reply = () => ({ status: 'finding', text });
fs.writeFileSync(record, baseDecisions);
script.suspendAt = name => name === 'match-proposals';
const midDeletePass1 = await runUntilSuspended(REPORT, { scheduledAt: '2027-01-09T15:30:00Z' });
script.suspendAt = null;
same(midDeletePass1.suspended, true, 'mid-call delete run suspends at match-proposals');
const midDeleteMatchers = midDeletePass1.calls.filter(c => c.name === 'match-proposals' && !c.replayed);
same(midDeleteMatchers.length, 1, 'mid-call delete pass 1 dispatches one live match-proposals call');
const midDeleteMatcher = midDeleteMatchers[0];
if (midDeleteMatcher.opts.environment || !midDeleteMatcher.opts.brief.includes('1 2026-01-02 Keep backups.') || !midDeleteMatcher.opts.brief.includes(`[${textMatches[0].clause}] retire backups`) || midDeleteMatcher.opts.brief.includes('unrelated private entry')) fail('mid-call delete pass 1 must send dated decisions and numbered report locally');
const midDeleteJournal = { ...script.journal };
const midDeleteAgents = { ...script.agentOutcomes };
fs.unlinkSync(record);
script.replayJournal = midDeleteJournal;
script.agentReplay = { ...midDeleteAgents, 'match-proposals': { outcome: 'done', value: decodeReply(midDeleteMatcher.opts.returns, { matches: textMatches }, 'reply') } };
const midDeletePass2 = await report(true, midDeletePass1.runId, { scheduledAt: '2027-01-09T15:30:00Z' });
script.replayJournal = null;
script.agentReplay = null;
same([...midDeletePass1.calls, ...midDeletePass2.calls].filter(c => c.name === 'match-proposals' && !c.replayed).length, 1, 'mid-call delete dispatches match-proposals once across both passes');
same(midDeletePass2.calls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 0, 'mid-call delete replay makes no live match-proposals call');
same(midDeletePass2.calls.filter(c => c.name === 'match-proposals' && c.replayed).length, 1, 'mid-call delete replay uses saved match-proposals selection');
const midDeleteFlagged = midDeletePass2.rows.slice(midEditPass2.rows.length).filter(x => x.outcome === 'flagged' && x.run === midDeletePass1.runId);
same(midDeleteFlagged.map(x => [x.proposals_unchecked, x.detail]), [[undefined, expectedTextBody]], 'mid-call delete replay still applies saved selection');
if (sends().at(-1).stdin.includes('retire backups') || sends().at(-1).stdin.includes(UNCHECKED) || midDeletePass2.summary !== expectedTextBody) fail('mid-call delete replay delivers filtered report without notice');

const multiDecisions = baseDecisions +
  '  Daily decision 2026-01-03 Keep nightly retries.\n' +
  '  Daily decision 2026-01-04 Keep manual deploys.\n';
const multiDraft = 'Two faults.\nFix: log failures, and stop nightly retries.\n\n1. Keep logs. Fix: keep logs and automate deploys.';
fs.writeFileSync(record, multiDecisions);
script.reply = () => ({ status: 'finding', text: multiDraft });
const multiBase = await report(true, "multi-base");
if (!multiBase.summary.endsWith(UNCHECKED_TAIL) || !sends().at(-1).stdin.endsWith(UNCHECKED_TAIL)) fail('multi-answer baseline must carry unchecked notice');
const multiRaw = multiBase.summary.slice(0, -UNCHECKED_TAIL.length);
const multiDelivered = sends().at(-1).stdin.slice(0, -UNCHECKED_TAIL.length);
const multiNumbered = lookBack.numberedReport(multiRaw);
const stopRetriesClause = Number(/\[(\d+)\] stop nightly retries/.exec(multiNumbered.brief)[1]);
const automateDeploysClause = Number(/\[(\d+)\] keep logs and automate deploys/.exec(multiNumbered.brief)[1]);
const multiMatches = [
  { clause: stopRetriesClause, answer: 2, mixed: 0 },
  { clause: automateDeploysClause, answer: 3, mixed: 1 },
];
script.suspendAt = name => name === 'match-proposals';
const multiPass1 = await runUntilSuspended(REPORT, { scheduledAt: '2027-01-10T15:30:00Z' });
script.suspendAt = null;
same(multiPass1.suspended, true, 'multi-answer scheduled run suspends at match-proposals');
const multiMatchers = multiPass1.calls.filter(c => c.name === 'match-proposals' && !c.replayed);
same(multiMatchers.length, 1, 'multi-answer pass 1 dispatches one live match-proposals call');
const multiMatcher = multiMatchers[0];
const expectedMultiAnswers =
  'Answers:\n' +
  '1 2026-01-02 Keep backups.\n' +
  '2 2026-01-03 Keep nightly retries.\n' +
  '3 2026-01-04 Keep manual deploys.\n' +
  'Report:\n';
if (multiMatcher.opts.environment || !multiMatcher.opts.brief.includes(expectedMultiAnswers) || !multiMatcher.opts.brief.endsWith(multiNumbered.brief) || multiMatcher.opts.brief.includes('unrelated private entry')) fail('multi-answer pass 1 must send full ordered dated decisions and numbered report locally');
const multiJournal = { ...script.journal };
const multiAgents = { ...script.agentOutcomes };
const multiRefs = multiJournal['match-decision-refs'].refs;
same([multiJournal['match-decision-refs'].status, multiRefs.map(r => r.slice(0, 10))], ['ok', ['2026-01-02', '2026-01-03', '2026-01-04']], 'multi-answer pass 1 journals all dated decision refs in order');
if (['Keep backups.', 'Keep nightly retries.', 'Keep manual deploys.'].some(s => JSON.stringify(multiJournal).includes(s))) fail('multi-answer journal must not store private decision text');
script.replayJournal = multiJournal;
script.agentReplay = { ...multiAgents, 'match-proposals': { outcome: 'done', value: decodeReply(multiMatcher.opts.returns, { matches: multiMatches }, 'reply') } };
const multiPass2 = await report(true, multiPass1.runId, { scheduledAt: '2027-01-10T15:30:00Z' });
script.replayJournal = null;
script.agentReplay = null;
const multiAllCalls = [...multiPass1.calls, ...multiPass2.calls];
same(multiAllCalls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 1, 'multi-answer scheduled run dispatches match-proposals once across both passes');
same(multiPass2.calls.filter(c => c.name === 'match-proposals' && !c.replayed).length, 0, 'multi-answer pass 2 makes no live match-proposals call');
same(multiPass2.calls.filter(c => c.name === 'match-proposals' && c.replayed).length, 1, 'multi-answer pass 2 replays saved match-proposals selection');
if (['Keep backups.', 'Keep nightly retries.', 'Keep manual deploys.'].some(s => JSON.stringify(script.journal).includes(s))) fail('multi-answer final journal must not store private decision text');
if (multiAllCalls.some(c => c.opts.brief.includes('unrelated private entry') || (c.name !== 'match-proposals' && ['Keep backups.', 'Keep nightly retries.', 'Keep manual deploys.'].some(s => c.opts.brief.includes(s))))) fail('multi-answer private record leaked');
same(script.journal['log-flagged'].matched, [
  { clause: stopRetriesClause, proposal: 'stop nightly retries', decision: multiRefs[1] },
  { clause: automateDeploysClause, proposal: 'keep logs and automate deploys', decision: multiRefs[2] },
], 'multi-answer replay logs dated refs for selected later answers');
const applyMultiExpected = body => body
  .replace(', and stop nightly retries', '')
  .replace('keep logs and automate deploys', 'keep logs and automate deploys [declined on 2026-01-04]');
const expectedMultiBody = applyMultiExpected(multiRaw);
const expectedMultiDelivered = applyMultiExpected(multiDelivered).replace(`[${REPORT} · multi-base]`, `[${REPORT} · ${multiPass1.runId}]`);
same(multiPass2.summary, expectedMultiBody, 'multi-answer summary applies later answers cleanly');
if (multiPass2.summary.includes(UNCHECKED) || sends().at(-1).stdin.includes(UNCHECKED)) fail('multi-answer matched report must not carry unchecked notice');
const multiFlagged = multiPass2.rows.slice(multiBase.rows.length).filter(row => row.outcome === 'flagged');
same(multiFlagged.map(row => [row.proposals_unchecked, row.detail]), [[undefined, expectedMultiBody]], 'multi-answer log appends complete filtered report without unchecked reason');
same(sends().at(-1).stdin, expectedMultiDelivered, 'multi-answer delivery applies later answers verbatim');
fs.writeFileSync(record, baseDecisions);
script.reply = () => ({ status: 'finding', text });

script.fails = name => name === 'match-proposals' ? 'offline' : null;
const offline = await report(true, "offline-run", { scheduledAt: "2027-01-04T15:30:00Z" });
if (!offline.summary.includes(text) || !sends().at(-1).stdin.includes(UNCHECKED) || !offline.rows.some(x => x.outcome === 'flagged' && x.proposals_unchecked === 'matcher failed')) fail('matching failure must be visible in log and delivered text and preserve the original');
script.fails = () => null;
for (const [schedDay, recordText, reason] of [['2027-01-05', '', 'no dated decisions'], ['2027-01-06', null, 'decision record unreadable']]) {
  if (recordText === null) fs.unlinkSync(record);
  else fs.writeFileSync(record, recordText);
  const unavailable = await report(true, `unavail-${schedDay}`, { scheduledAt: `${schedDay}T15:30:00Z` });
  if (!unavailable.rows.some(x => x.proposals_unchecked === reason) || !sends().at(-1).stdin.includes(UNCHECKED) || !unavailable.summary.includes(text)) fail(reason);
}
script.reply = () => allClear();
console.log(JSON.stringify({ ok: true }));
});
"""

# A try-out (`t3 workflow start <job> --input '{"tryOut":true}'`): the same run, but nothing of it reaches the real log, the owner, the coordinator, the saved threads or the page.
TRY_OUT = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const [REPORT, REPLAY] = ['steward-retro-mistakes-report', 'steward-retro-intent-replay'];
const day = (n) => { Date.prototype.getDay = () => n; };
day(3);
replayStandIns();
const realLog = path.join(tmpState, 'agent-ops', 'workflows.jsonl');
const own = path.join(tmpState, 'look-back-try-out');
const ownLog = path.join(own, 'runs.jsonl');
const threads = process.env.STEWARD_THREADS_PATH;
fs.writeFileSync(threads, '{"steward-retro-lead":"lead"}');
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
  same(read(threads), '{"steward-retro-lead":"lead"}', `${name}: the saved threads stay`);
  const wantOutcome = r.outcome === 'failed' ? 'turn-failed' : r.outcome;
  if (!r.rows.length || r.rows.at(-1).outcome !== wantOutcome || r.rows.some((row) => row.workflow !== name)) fail(`${name}: rows in its own log: ${JSON.stringify([r.outcome, r.rows])}`);
  if (r.model && (r.model.thread || !r.model.title.includes('try-out') || !r.model.brief.includes('This is a try-out'))) fail(`${name}: a new thread that knows it: ${JSON.stringify(r.model).slice(0, 400)}`);
  return r;
};
const days = (r) => [...new Set(r.calls.filter((c) => c.opts.environment).map((c) => /count_days\.py (\d)`/.exec(c.opts.brief)[1]))].join();
let r;

// what goes wrong is told to nobody
const cfg = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
const shipped = fs.readFileSync(cfg, 'utf8');
fs.writeFileSync(cfg, shipped.replace('look_back_computers:', 'look_back_computers:\n  - broken'));
same((await tryOut(REPORT)).outcome, 'config-failed', 'a broken list');
fs.writeFileSync(cfg, shipped);

// the report, on a Wednesday: not published, in a folder of its own that starts with the saved weeks
const realState = path.join(tmpState, 'mistakes-report');
fs.mkdirSync(path.join(realState, 'snapshots'), { recursive: true });
fs.writeFileSync(path.join(realState, 'snapshots', 'week.json'), '{}');
const page = path.join(own, 'mistakes-report', 'page.html');
const args = path.join(tmpRoot, 'report-args');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('try-report', `echo "$*" > '${args}'\nfor last; do :; done\nls "$last/snapshots" >> '${args}'\necho page > "$last/page.html"\necho "page written to $last/page.html"`);
r = await tryOut(REPORT);
same([r.outcome, r.rows[0].outcome, r.rows[0].detail, read(page)], ['healthy', 'precheck-wake', page, 'page\n'], 'the row names the page file and the try-out wakes the daily retro model');
if (!read(args).endsWith(` --no-publish --state-dir ${path.dirname(page)}\nweek.json\n`)) fail(`not published, and it has the saved weeks: ${read(args)}`);
same(fs.readdirSync(realState), ['snapshots'], 'the real folder stays as it is');
const decisionsFile = path.join(os.homedir(), '.local/share/coordinator-workspace/owner-calls.md');
fs.mkdirSync(path.dirname(decisionsFile), { recursive: true });
fs.writeFileSync(decisionsFile, '  Daily decision 2026-01-02 Keep backups.\n');
r = await tryOut(REPORT, 'Three faults.\nFix: retry, and retire backups.');
same([r.outcome, r.calls.some(c => c.name === 'match-proposals'), fs.readdirSync(realState)], ['flagged', false, ['snapshots']], 'try-out with finding and dated decisions makes no match-proposals call and creates no day claim');
if (!r.rows.some(row => row.outcome === 'flagged' && row.proposals_unchecked === 'try-out skipped matching')) fail(`try-out log must note matching was left out: ${JSON.stringify(r.rows)}`);
if (!r.summary.includes('Not checked today against proposals he already turned down.') || !r.summary.includes('retire backups')) fail(`try-out result must preserve finding and note matching was left out: ${r.summary}`);
fs.rmSync(decisionsFile, { force: true });
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('published', 'echo https://shartifacts.example/a/1');
same((await tryOut(REPORT)).outcome, 'precheck-failed', 'a report that did publish is no good try-out');

// the Monday check, on a Wednesday; the refusals of review-intent go to a log of its own too
writeMergedPrs(mergedPr('o/a', 1, 'Intent: x', 1), mergedPr('o/a', 2, 'Intent: x', 2));
standIn('review-intent', 'echo refused >> "$AGENT_HARNESS_GUARD_LOG"; [ "$2" = "o/a#1" ] || { echo "not here" >&2; exit 2; }; echo "## Owner intent of $2"');
r = await tryOut(REPLAY, 'o/a#1 departs\nrevert it');
same([r.outcome, [0, 1, 3].map((i) => r.summary.split('\n')[i]), r.rows[0].read, r.rows[0].not_read], ['flagged', ['o/a#1 departs', 'revert it', '1 checked. Picked but not checked (1): o/a#2 (exit 2: not here).'], ['omarchy'], []], 'the Monday check');
if (!/nothing stops you: publish no page.*no comment.*in your reply/.test(r.model.brief) || /keeps you read-only/.test(r.model.brief)) fail(`what it is asked, and that nothing stops it: ${r.model.brief}`);
same(read(path.join(own, 'guard.jsonl')), 'refused\nrefused\n', 'the refusals');
standIn('review-intent', 'exit 2');
r = await tryOut(REPLAY);
same([r.outcome, r.calls.length], ['flagged', 0], 'none checked: no model');

// only on the computer of the job, and only while the job is on
process.env.STEWARD_HOSTNAME = 'agent-host';
for (const name of [REPORT, REPLAY]) same([(r = await tryOut(name)).outcome, r.calls.length], ['skipped-disabled', 0], `${name} on another computer`);
process.env.STEWARD_HOSTNAME = 'omarchy';

// an input that is not exactly a try-out starts nothing: it never becomes a real run
const other = [{ tryout: true }, { tryOut: false }, { tryOut: 'true' }, { tryOut: true, x: 1 }, { monday: true }, { tryOut: true, monday: false }, { tryOut: true, scheduledAt: 'now' }];
for (const name of [REPORT, REPLAY]) {
  for (const input of name === REPORT ? other : [...other, { tryOut: true, monday: true }]) {
    r = await run(name, input);
    same([r.outcome, r.calls.length, r.rows, read(realLog), asks.length], ['bad-input', 0, [], '', 0], `${name} ${JSON.stringify(input)}`);
  }
}
// T3 drops the fields a payload does not name, so a mistyped one would not be seen: these two take every field
for (const w of registered.filter((x) => x.name.startsWith('steward-'))) same('_rec' in w.opts.payload, [REPORT, REPLAY].includes(w.name), `the payload of ${w.name}`);

// the schedule, and a start by hand with no input, are the real run as before: also right after a try-out
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('published-real', 'echo https://shartifacts.example/a/real');
for (const payload of [{ scheduledAt: '2026-12-23T07:30:00Z' }, {}]) {
  same((await run(REPORT, payload)).outcome, 'healthy', 'and the page + daily retro run every day');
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
const argsFile = path.join(tmpRoot, 'helper-report-args.json');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('report-helper', `python3 -c 'import json, sys; json.dump(sys.argv[1:], open("${argsFile}", "w"))' "$@"\necho https://shartifacts.example/a/helper`);
const { result } = await runAsync('steward-retro-mistakes-report', {});
const [, computersArg, , othersArg] = JSON.parse(fs.readFileSync(argsFile, 'utf8'));
if (result.outcome !== 'healthy' || !computersArg.includes('Not read: none.') || !othersArg.includes('"refused":{"merge":1}') || othersArg.includes('PRIVATE')) fail(JSON.stringify([result, computersArg, othersArg]));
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
same([r.result.outcome, r.result.summary], ['healthy', 'Read: omarchy (this computer) and GitHub, which has the pull requests from every computer. No other computer is read for this check.\n1 checked.\nNothing new.\nOther PRs merged in the last 7 days, not checked: 1.\nThey name no approved request (1): cartwmic/dotfiles #9.'], 'the request is found');
if (!r.calls[0].opts.brief.includes('### cartwmic/dotfiles#1\n## Owner intent') || !r.calls[0].opts.brief.includes('> 1. Keep the tea warm.')) fail(`the model gets the owner's words: ${r.calls[0].opts.brief}`);
writeMergedPrs(...digests.map((d, i) => mergedPr('cartwmic/dotfiles', i + 1, `Intent: ${d}`, 5 + i)));
r = await runAsync('steward-retro-intent-replay', {});
if (r.result.outcome !== 'flagged' || !/^1 of 2 merged PRs could not be checked [^]*\n1 checked\. Picked but not checked \(1\): cartwmic\/dotfiles#2 \(exit 2: .*cannot be read/.test(r.result.summary)) fail(`the one with no request on disk: ${JSON.stringify(r.result)}`);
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
