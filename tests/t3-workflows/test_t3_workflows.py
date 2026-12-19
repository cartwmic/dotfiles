#!/usr/bin/env python3
"""Black-box and runtime-contract tests for native ~/.t3/workflows/: the `change` workflow (reviewers, slices, intent, bar, locks, loop, notice, Plane steps), the run contract, the source-reading checks over every workflow, and the suite-receipt helper.

The tests are one file of three (this one, test_t3_workflows_gate_and_watchdog.py, test_t3_workflows_stewards.py), split so the three run at the same time and each takes about
a third of the time. Each runs the workflows against the strict stand-in for the T3 runtime in harness_lib.py (its PRELUDE).

    python3 tests/t3-workflows/test_t3_workflows.py
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import suite_receipt_fixture as SRF  # noqa: E402
import node_worker  # noqa: E402
from harness_lib import full_seat, real_route, scratch_policy  # noqa: E402
from harness_lib import AGENT_CHECK_DIR, CHANGE_COMMON, EXPECTED_FILES, EXPECTED_K8S_CRONJOBS, EXPECTED_SCHEDULED, EXPECTED_SYSTEMD_TIMERS, EXPECTED_T3_REMINDERS, EXPECTED_T3_TASKS, EXPECTED_USER_TIMERS, LIFECYCLE, OMARCHY_STEWARDS, PLANE_CLIENT, REMOVED_STEWARDS, SKILLS_DIR, WF_DIR, run_harness, workflow_source  # noqa: E402


CONTRACT = r"""
runScenario(async () => {
// 1. isScheduleEnabledInText works for every approved schedule (workflows and the plane-sync timer), including the last entry
const approvalsRaw = fs.readFileSync(approvalsPath, 'utf8');
const scheduled = JSON.parse(process.argv[6]);
// where each approved schedule runs: the stewards and the link renewal on the pod, the watchdog on both machines, the systemd timers (no systemd in the pod) on omarchy, the two CronJobs in the homelab cluster
const userTimers = JSON.parse(process.argv[8]);
const t3Tasks = JSON.parse(process.argv[9]);
const reminders = JSON.parse(process.argv[10]);
const hostsOf = (n) => (n === 'watchdog-hourly' ? ['omarchy', 'agent-host'] : n === 'coordinator-clear' ? ['omarchy'] : n === 'steward-obligations' ? ['omarchy'] : userTimers.includes(n) ? ['omarchy'] : ['seedbox-sweeper', 'syncthing-watch', 'homelab-steward-renovate'].includes(n) ? ['homelab-cluster'] : n === 'pve-pool01-replicate' ? ['pve'] : reminders.includes(n) ? ['omarchy'] : t3Tasks.includes(n) ? ['budget-steward'] : ['agent-host']);
// The owner's reset (decision 6252) keeps the obligations steward off in the shipped file until the obligations kernel is wired: the one entry that is not enabled.
const shippedOff = ['steward-obligations'];
for (const name of scheduled) {
  const host = hostsOf(name)[0];
  if (shippedOff.includes(name)) {
    if (stewardsMod.isScheduleEnabledInText(approvalsRaw, name, host)) fail(`isScheduleEnabledInText returned true for the shipped-off entry: ${name}`);
    continue;
  }
  if (!stewardsMod.isScheduleEnabledInText(approvalsRaw, name, host)) fail(`isScheduleEnabledInText returned false for enabled entry: ${name}`);
  const disabled = approvalsRaw.replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?enabled:\\s*)true`), '$1false');
  if (stewardsMod.isScheduleEnabledInText(disabled, name, host)) fail(`isScheduleEnabledInText returned true for disabled entry: ${name}`);
}
for (const name of JSON.parse(process.argv[7])) {
  if (stewardsMod.isScheduleEnabledInText(approvalsRaw, name)) fail(`removed steward still approved: ${name}`);
}

// `hosts:` on an entry: it runs only on a listed host (case ignored); without `hosts:` it runs anywhere; a damaged list is never "everywhere"
const APPROVED = ['approved_by: michael', 'approved_at: "2026-12-02"']; // an entry runs only when it also says who approved it and when
const entry = (lines) => `version: 1\nschedules:\n  other:\n    enabled: true\n    hosts: [elsewhere]\n${APPROVED.map((l) => `    ${l}`).join('\n')}\n  mine:\n${[...lines, ...APPROVED].map((l) => `    ${l}`).join('\n')}\n  after:\n    enabled: true\n${APPROVED.map((l) => `    ${l}`).join('\n')}\n`;
const on = (lines, host) => stewardsMod.isScheduleEnabledInText(entry(lines), 'mine', host);
same(on(['enabled: true'], 'any-host'), true, 'no hosts: runs on any host');
same(on(['enabled: true'], undefined), true, 'no hosts: needs no hostname');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'omarchy'), true, 'an inline list names this host');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'agent-host'), true, 'an inline list names this host (first)');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'Omarchy'), true, 'the match ignores case');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'laptop'), false, 'a host not on the list');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'omarchy2'), false, 'a prefix of a listed name is not a match');
same(on(['hosts: [omarchy]', 'enabled: true'], 'omarchy'), true, 'hosts: before enabled:');
same(on(['hosts: [omarchy]', 'enabled: true'], 'laptop'), false, 'hosts: before enabled: still refuses another host');
same(on(['enabled: true', 'hosts: ["agent-host", \'omarchy\']  # where it runs'], 'omarchy'), true, 'quotes and a comment');
same(on(['enabled: true', 'hosts:', '  - agent-host', '  - omarchy', 'notes: x'], 'omarchy'), true, 'a block list names this host');
same(on(['enabled: true', 'hosts:', '  - agent-host', '  - omarchy', 'notes: x'], 'laptop'), false, 'a block list without this host');
same(on(['enabled: false', 'hosts: [omarchy]'], 'omarchy'), false, 'enabled: false wins over a listed host');
same(on(['enabled: true', 'hosts: [omarchy]'], undefined), false, 'hosts: with no hostname matches nothing');
for (const bad of ['hosts: []', 'hosts:', 'hosts: omarchy', 'hosts: {omarchy: 1}', 'hosts: [ , ]']) {
  same(on(['enabled: true', bad], 'omarchy'), false, `a damaged list (${bad}) never means everywhere`);
}
same(stewardsMod.isScheduleEnabledInText(entry(['enabled: true']), 'other', 'omarchy'), false, 'the neighbour entry list is its own');
same(stewardsMod.isScheduleEnabledInText(entry(['enabled: true']), 'after', 'omarchy'), true, 'the entry after one with hosts: is unaffected');

// One table of approval cases (tests/support/schedule_approval_cases.json), run by every reader of the file: this one, plane_sync_gate and qmd_refresh_check each run every row.
const caseTable = JSON.parse(fs.readFileSync(path.resolve(path.dirname(approvalsPath), '../../tests/support/schedule_approval_cases.json'), 'utf8')).cases;
if (caseTable.length < 30) fail(`the approval case table shrank to ${caseTable.length} rows`);
for (const c of caseTable) {
  const text = c.yaml.join('\n') + '\n';
  same(stewardsMod.scheduleApproval(text, c.name, c.host), { ok: c.ok, reason: c.reason }, `approval case ${c.id}`);
  same(stewardsMod.isScheduleEnabledInText(text, c.name, c.host), c.ok, `isScheduleEnabledInText case ${c.id}`);
}
// the reasons come in a fixed order: not-found, disabled, host-mismatch, approval-incomplete
same(stewardsMod.scheduleApproval(entry(['enabled: true', 'hosts: [omarchy]']), 'mine', undefined).reason, 'host-mismatch', 'hosts: with no hostname is a host mismatch, not an incomplete approval');
// the HEALTHY reply rule: the bare token, in any case, with at most one wrapper and one closing . or !; extra words are a report
for (const reply of ['HEALTHY', 'healthy', 'HEALTHY.', 'HEALTHY!', 'NONE', 'none', '**HEALTHY**', '`HEALTHY`', '__NONE__', '*healthy*', '**HEALTHY.**', '`HEALTHY`.', '  HEALTHY\n', '']) {
  same(stewardsMod.isHealthyReply(reply), true, `a healthy reply: ${JSON.stringify(reply)}`);
}
for (const reply of ['HEALTHY but X', 'HEALTHY\nbut X', 'HEALTHY \u2014 nothing to report', 'NOT HEALTHY', 'UNHEALTHY', 'HEALTHY-ish', 'HEALTHY..', '**HEALTHY', 'HEALTHYX', 'NONE of the above', 'pod x is down']) {
  same(stewardsMod.isHealthyReply(reply), false, `a flagged reply: ${JSON.stringify(reply)}`);
}
same(['HEALTHY but X', 'HEALTHY-ish', 'NONE of the above', '**HEALTHY**'].map(stewardsMod.startsWithAllClear), [true, true, true, true], 'replies that begin with the all-clear word');
same(['NOT HEALTHY', 'UNHEALTHY', 'pod x is down'].map(stewardsMod.startsWithAllClear), [false, false, false], 'replies that do not');
// the repo's own approvals file pins every entry: no entry leaves out `hosts:`; each steward and the link renewal runs on the pod only (never on both machines); the systemd timers stay on omarchy; the watchdog is on both
const shippedNames = [...approvalsRaw.matchAll(/^  ([A-Za-z0-9_-]+):\s*$/gm)].map((m) => m[1]);
const shippedHosts = approvalsRaw.match(/^    hosts: \[[^\]]+\]\s*$/gm) || [];
if (shippedNames.length < 1 || shippedHosts.length !== shippedNames.length) fail(`every shipped schedule needs a hosts: list: ${shippedHosts.length} of ${shippedNames.length}`);
for (const entryName of shippedNames) {
  const want = hostsOf(entryName);
  for (const host of ['omarchy', 'agent-host']) {
    same(stewardsMod.isScheduleEnabledInText(approvalsRaw, entryName, host), want.includes(host) && !shippedOff.includes(entryName), `${entryName} on ${host}`);
  }
  if (shippedOff.includes(entryName)) { same(stewardsMod.scheduleApproval(approvalsRaw, entryName, want[0]).reason, 'disabled', `${entryName} is shipped off`); continue; }
  // every shipped entry names who approved it and when: none is refused as incomplete on the host it runs on
  same(stewardsMod.scheduleApproval(approvalsRaw, entryName, want[0]), { ok: true, reason: 'ok' }, `${entryName} is fully approved`);
}

// 3. A steward body runs under the strict mock
const stewardRes = await runAsync('steward-token-efficiency', {});
if (stewardRes.result.outcome !== 'healthy' && stewardRes.result.outcome !== 'flagged') fail(`steward-token-efficiency failed under strict mock: ${JSON.stringify(stewardRes.result)}`);

// 4. change: a full shared-bar run, models from ~/.config/agent-harness/seat-models.json, Owner Intent verbatim, isolated worktree
const tmpRepo = newRepo();
const sentinelIntent = 'OWNER-INTENT-VERBATIM-SENTINEL-F1-0';
const customBranch = 'feat/f1-test-branch';
setBar(tmpRepo, 'shared'); // the bar comes from the repo's origin remote, not the payload
const changeRun = await runAsync('change', { name: 'f1-test', project: '/registered/mac/path', projectPath: tmpRepo, goal: 'test goal', branch: customBranch, ownerIntent: sentinelIntent, planeItem: 'WORK-90', liveRequirements: [], verifyCommand: 'git diff --check HEAD && git show --check --format= HEAD' });
const changeRes = changeRun.result;
if (changeRes.outcome !== 'completed') fail(`change workflow failed under strict mock: ${JSON.stringify(changeRes)}`);
if (!changeRes.worktreePath || path.resolve(changeRes.worktreePath) === path.resolve(tmpRepo) || !fs.existsSync(changeRes.worktreePath)) fail(`change workflow did not get an isolated worktree from T3: ${JSON.stringify(changeRes)}`);
if (changeRes.branch !== customBranch) fail(`change workflow ignored custom branch: got ${changeRes.branch}`);
dropWorktree(tmpRepo, changeRes);
if (!stepNames.includes('check-plan')) fail('change with an ownerIntent did not run the journaled check-plan step');
if (stepNames.indexOf('check-plan') < stepNames.indexOf('log-explore') || stepNames.indexOf('check-plan') > stepNames.indexOf('mark-plan-check-start')) fail('check-plan must run after explore-and-plan and before the reviewers');
same(intentCaptured('messages'), sentinelIntent, 'agent-check intent was given the owner intent verbatim');
same(intentCaptured('delivered'), passReply('explore-and-plan'), 'agent-check intent was given the proposed plan');
same(intentCaptured('asks'), 'test goal', 'agent-check intent was given the goal as the asks');
if (intentCalls().length !== 1 || !/--turn-key change:f1-test\b/.test(intentCalls()[0]) || /--model/.test(intentCalls()[0])) fail(`unexpected agent-check intent call: ${JSON.stringify(intentCalls())}`);
if (!logRows().find((r) => r.workflow === 'change' && r.run === 'f1-test' && r.stage === 'check-plan' && r.outcome === 'passed' && typeof r.duration_ms === 'number')) fail('change did not log the check-plan outcome');
same(changeRun.calls.map((c) => c.name), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'implement', 'checkin-c1-opus', 'checkin-c1-neon', 'diff-review-opus', 'diff-review-neon'], 'change agent order: the dropped-asks check-in sits between implement and the diff review');
for (const c of changeRun.calls) {
  if (!String(c.opts.brief || '').includes(sentinelIntent)) fail(`change stage ${c.name} did not receive ownerIntent verbatim`);
}
const by = (n) => changeRun.calls.find((c) => c.name === n);
same(by('explore-and-plan').opts.model, modelOf(seatModels.planner), 'planner model');
same(by('implement').opts.model, modelOf(seatModels.builder), 'builder model');
seatModels.reviewers.forEach((r) => {
  same(by(`plan-check-${r.name}`).opts.model, modelOf(r), `${r.name} intent-check model`);
  same(by(`diff-review-${r.name}`).opts.model, modelOf(r), `${r.name} diff-review model`);
  if (!by(`diff-review-${r.name}`).opts.brief.includes(`Seat: Reviewer — ${r.label}`)) fail(`${r.name} brief does not name its seat from the config`);
});
const implCall = by('implement');
same(implCall.opts.workspace, { type: 'worktree', baseRef: 'HEAD', branch: customBranch }, 'the first builder call asks T3 for a worktree on the run branch (this repo has no origin/main, so HEAD; no startFromOrigin: nothing is fetched)');
same(implCall.worktreePath, changeRes.worktreePath, 'the worktree the run reports is the one T3 made for the builder');
for (const mark of ['mark-explore-start', 'mark-plan-check-start', 'mark-approval-start', 'mark-implement-start', 'mark-review-start']) {
  if (!stepNames.includes(mark)) fail(`missing journaled start-timestamp step: ${mark}`);
}
for (const st of ['explore-and-plan', 'plan-check', 'plan-approval', 'prepare-worktree', 'worktree-resolve', 'implement', 'checkin', 'verify', 'diff-review']) {
  if (!logRows().find((r) => r.workflow === 'change' && r.run === 'f1-test' && r.stage === st && typeof r.duration_ms === 'number')) fail(`change workflow did not log duration_ms for stage ${st}`);
}

// The probe row: key names of the planner step result, never its text.
const probeRow = logRows().find((r) => r.workflow === 'change' && r.run === 'f1-test' && r.stage === 'explore-and-plan' && r.outcome === 'result-keys');
if (!probeRow) fail('change did not log the explore-and-plan result-keys probe row');
else {
  same(probeRow.keys, ['thread', 'value'], 'the result-keys probe row lists the planner result key names');
  same(Object.keys(probeRow).sort(), ['keys', 'outcome', 'run', 'stage', 'utc', 'workflow'], 'the result-keys probe row has only the expected fields');
  if (['What changes', 'planned test change'].some((s) => JSON.stringify(probeRow).includes(s))) fail('the result-keys probe row leaked planner text');
}

// 5. Fail closed: an existing branch must NOT invoke implement or edit main
const callsBefore = intentCalls().length;
const existing = await runAsync('change', { name: 'f1-fail-closed', project: '/registered/mac/path', projectPath: tmpRepo, goal: 'must fail closed on existing branch', branch: customBranch, planeItem: 'WORK-91', liveRequirements: [], verifyCommand: 'git diff --check HEAD && git show --check --format= HEAD' });
if (existing.result.outcome !== 'worktree-failed') fail(`expected worktree-failed on existing branch, got ${JSON.stringify(existing.result)}`);
if (stepNames.filter((n) => n === 'check-plan').length !== 1 || intentCalls().length !== callsBefore) fail('a change with no ownerIntent ran agent-check intent');
if (existing.calls.find((c) => c.name === 'implement')) fail('change workflow invoked implement after prepare-worktree failed (fail-open onto main)!');

// 6. merge-gate never merges on a timeout or failing checks (it polls the PR's checks itself: pending past the ceiling is a timeout, a failing check blocks)
const GATE_URL = 'https://github.com/cartwmic/scratch/pull/1'; // a personal repo: merge-gate takes the bar from the PR's repo and seats/bars.json
setGh({ pr: { statusCheckRollup: [{ status: 'IN_PROGRESS', name: 'ci' }] } });
if ((await runAsync('merge-gate', { project: '/tmp', projectPath: newRepo(), prUrl: GATE_URL, changeRecord: writeRecord() })).result.merged !== false) fail('merge-gate merged while a check was still pending past the ceiling!');
setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } });
if ((await runAsync('merge-gate', { project: '/tmp', projectPath: newRepo(), prUrl: GATE_URL, changeRecord: writeRecord() })).result.merged !== false) fail('merge-gate merged when a check was failing!');
resetGh();
if (mergeGateMod.checksAreClean([{ state: 'FAILURE' }]).ok !== false) fail('checksAreClean failed open on StatusContext FAILURE!');
if (mergeGateMod.checksAreClean([{ state: 'PENDING' }]).ok !== false) fail('checksAreClean failed open on StatusContext PENDING!');
if (mergeGateMod.checksAreClean([{ status: 'COMPLETED', conclusion: '' }]).ok !== false) fail('checksAreClean failed open on empty CheckRun conclusion!');
if (mergeGateMod.checksAreClean([{ state: 'SUCCESS' }, { status: 'COMPLETED', conclusion: 'SUCCESS' }]).ok !== true) fail('checksAreClean rejected clean checks!');
for (const [what, rollup] of [['a rollup that is not a list', null], ['an empty rollup', []], ['only the gate\'s own status', [{ context: 'merge-gate/passed', state: 'SUCCESS' }]], ['a missing rollup', undefined]]) {
  if (mergeGateMod.checksAreClean(rollup).ok !== false) fail(`checksAreClean failed open on ${what}!`);
}
if (mergeGateMod.checksAreClean([{ state: 'SUCCESS' }, { context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'merge-gate/passed', status: 'COMPLETED', conclusion: 'FAILURE' }]).ok !== true) fail('checksAreClean counted the gate\'s own status!');
if (mergeGateMod.checksAreClean([{ name: 'fast', status: 'COMPLETED', conclusion: 'SUCCESS' }, FULL_TESTS, { name: 'ci-time-budget', status: 'COMPLETED', conclusion: 'FAILURE', detailsUrl: 'https://github.com/cartwmic/dotfiles/actions/runs/1/job/4' }], 'cartwmic/dotfiles').ok !== false) fail('checksAreClean let a failed required ci-time-budget pass on dotfiles!');
if (mergeGateMod.checksAreClean([FULL_TESTS, FULL_BUDGET], 'cartwmic/dotfiles').ok !== false) fail('checksAreClean passed on the budget pair alone!');
if (mergeGateMod.checksPending([{ context: 'merge-gate/passed', state: 'PENDING' }]) !== false || mergeGateMod.checksPending([{ name: 'ci-time-budget', status: 'IN_PROGRESS' }], 'cartwmic/dotfiles') !== true || mergeGateMod.checksPending([{ context: 'ci', state: 'PENDING' }]) !== true) fail('checksPending must ignore gate checks and wait on the required budget');
if (mergeGateMod.checksAreClean([{ name: 'fast', status: 'COMPLETED', conclusion: 'SUCCESS' }, { name: 'reached-lines', status: 'COMPLETED', conclusion: 'FAILURE' }]).ok !== true) fail('checksAreClean blocked on advisory reached-lines FAILURE!');
if (mergeGateMod.checksPending([{ name: 'reached-lines', status: 'IN_PROGRESS' }]) !== false) fail('checksPending waited on advisory reached-lines!');

console.log(JSON.stringify({ ok: true, workflows: registered.map((w) => w.name), triggers: Object.fromEntries(registered.map((w) => [w.name, w.opts.triggers])) }));
});
"""


REVIEWERS = r"""
runScenario(async () => {
const repo = newRepo();
const called = (calls, prefix) => calls.filter((c) => c.name.startsWith(prefix)).map((c) => c.name);

// the seat file with exactly one reviewer: one intent check and one diff review, nothing else
process.env.SEAT_MODELS_PATH = seatFile((m) => { m.reviewers = [m.reviewers[1]]; });
let one = await runAsync('change', changePayload(repo));
dropWorktree(repo, one.result);
same(called(one.calls, 'plan-check'), ['plan-check-neon'], 'intent checks with one reviewer');
same(called(one.calls, 'diff-review'), ['diff-review-neon'], 'diff reviews with one reviewer');
if (one.result.outcome !== 'completed') fail(`one reviewer, PASS: ${JSON.stringify(one.result)}`);
same(one.calls.find((c) => c.name === 'diff-review-neon').opts.model, modelOf(seatModels.reviewers[1]), 'the one reviewer runs on its configured model');

// the repo's own file: both reviewers, and the change passes only if every one of them passes
process.env.SEAT_MODELS_PATH = modelsPath;
const both = await runAsync('change', changePayload(repo));
dropWorktree(repo, both.result);
same(called(both.calls, 'plan-check'), ['plan-check-opus', 'plan-check-neon'], 'intent checks with two reviewers');
same(called(both.calls, 'diff-review'), ['diff-review-opus', 'diff-review-neon'], 'diff reviews with two reviewers');
if (both.result.outcome !== 'completed') fail(`two reviewers, both PASS: ${JSON.stringify(both.result)}`);
script.reply = (name) => (name.startsWith('diff-review-neon') ? 'VERDICT: FAIL\nnope' : passReply(name));
const split = await runAsync('change', changePayload(repo));
dropWorktree(repo, split.result);
if (split.result.outcome !== 'review-failed') fail(`one of two reviewers FAIL must be review-failed, got ${JSON.stringify(split.result)}`);
script.reply = passReply;

// fail closed: no seat file, an unreadable one, a bad option, and no reviewers each end the run before any agent starts, with the workflow's own outcome
const broken = {
  'missing file': '/nonexistent/models.json',
  'empty reviewers': seatFile((m) => { m.reviewers = []; }),
  'reviewers not a list': seatFile((m) => { m.reviewers = 'opus'; }),
  'options not an array': seatFile((m) => { m.planner.options = { effort: 'high' }; }),
  'option without a value': seatFile((m) => { m.builder.options = [{ id: 'effort' }]; }),
  'duplicate reviewer name': seatFile((m) => { m.reviewers[1].name = m.reviewers[0].name; }),
  'a seat is missing': seatFile((m) => { delete m.scout; }),
};
for (const [what, file] of Object.entries(broken)) {
  process.env.SEAT_MODELS_PATH = file;
  const r = await runAsync('change', changePayload(repo));
  if (r.result.outcome !== 'config-failed') fail(`${what}: expected config-failed, got ${JSON.stringify(r.result)}`);
  if (r.calls.length !== 0) fail(`${what}: an agent started although the seat file is unusable: ${JSON.stringify(r.calls.map((c) => c.name))}`);
}
process.env.SEAT_MODELS_PATH = modelsPath;
console.log(JSON.stringify({ ok: true }));
});
"""


STAGE_COST = r"""
runScenario(async () => {
const repo = newRepo();
script.reply = passReply;
const near = (a, b, what) => { if (typeof a !== 'number' || Math.abs(a - b) > 1e-9) fail(`${what}: expected ${b}, got ${a}`); };
const rowsOf = (runId) => logRows().filter((x) => x.workflow === 'change' && x.t3_run === runId);
const usageOf = (runId) => rowsOf(runId).filter((x) => x.outcome === 'usage');
const totalOf = (runId) => rowsOf(runId).filter((x) => x.outcome === 'total');
const recordOf = (name) => JSON.parse(fs.readFileSync(path.join(tmpState, 'agent-ops', 'change-records', `${name}.json`), 'utf8'));
const oneReviewer = () => { process.env.SEAT_MODELS_PATH = seatFile((m) => { m.reviewers = [m.reviewers[1]]; }); };
const bothReviewers = () => { process.env.SEAT_MODELS_PATH = modelsPath; };
const FIXED = [10, 20, 100, 5, 7, 0.5, 0.25, 0.75, null, false];
const numbers = (x) => [x.input_tokens, x.output_tokens, x.cache_read_tokens, x.cache_write_5m_tokens, x.cache_write_1h_tokens, x.cost_usd, x.advisor_cost_usd, x.cost_total_usd, x.usage_reason, x.incomplete];

// 0. harness self-test: Effect.all waits on an effect that yields a promise and returns the plain array, in order
const allOut = await runEffectSync(Effect.gen(function* () {
  return yield* Effect.all([Effect.gen(function* () { return 1; }), Effect.gen(function* () { return yield* Effect.promise(() => Promise.resolve().then(() => 2)); }), Effect.gen(function* () { return 3; })], { concurrency: 'unbounded' });
}));
same(allOut, [1, 2, 3], 'Effect.all over [sync, promise, sync] returns the three values in order');

// 1. every agent stage writes one `usage` row keyed by t3_run, the total row is apart from them, and the record carries the same total
setUsage('ok');
const ok = await runAsync('change', changePayload(repo));
dropWorktree(repo, ok.result);
same(ok.result.outcome, 'completed', 'a run with usage logging completes');
const u = usageOf(ok.runId);
same(u.map((x) => x.stage).sort(), ok.calls.map((c) => c.name).sort(), 'one usage row per agent call (explore, plan checks, build, check-ins, diff reviews, closeout reviews)');
for (const x of u) {
  same(numbers(x), FIXED, `the usage row of ${x.stage}`);
  if (!x.thread || !String(x.thread).startsWith('thr-')) fail(`the usage row of ${x.stage} has no thread: ${JSON.stringify(x.thread)}`);
  if (typeof x.reader_ms !== 'number') fail(`${x.stage}: no reader_ms`);
  same(x.by_rate[0].rate_key, 'claude-sonnet-5-5', `${x.stage}: by_rate shows its working`);
  if (x.duration_ms !== undefined) fail(`${x.stage}: a usage row carries no duration_ms`);
}
same(usageCallsFor(u), true, 'the reader was asked for each stage thread');
function usageCallsFor(rows) { const calls = usageCalls(); return rows.every((x) => calls.some((c) => c === `thread ${x.thread} --json`)); }
const tot = totalOf(ok.runId);
same(tot.length, 1, 'one usage-total row');
same([tot[0].stage, tot[0].outcome], ['usage-total', 'total'], 'the total row is not a usage row');
same([tot[0].stages, tot[0].stages_null, tot[0].stages_incomplete, tot[0].null_reasons], [u.length, 0, 0, {}], 'the total counts every stage and none null');
near(tot[0].cost_total_usd, 0.75 * u.length, 'total cost_total_usd');
near(tot[0].cost_usd, 0.5 * u.length, 'total cost_usd');
near(tot[0].input_tokens, 10 * u.length, 'total input_tokens');
const rec = recordOf(ok.result.name);
same([rec.usage.stages, rec.usage.cost_total_usd], [u.length, tot[0].cost_total_usd], 'the change record has the same total');

// 2. two runs with the same name and different t3_run do not mix
const payload2 = changePayload(repo);
const rA = await runAsync('change', payload2);
dropWorktree(repo, rA.result);
const rB = await runAsync('change', { ...payload2, planeItem: `WORK-${900 + Math.floor(Math.random() * 90)}`, branch: undefined });
dropWorktree(repo, rB.result);
for (const r of [rA, rB]) same(usageOf(r.runId).length, r.calls.length, `run ${r.runId}: usage rows equal its agent calls`);

// 3. a reader that says the thread is not Claude's keeps that reason; one that fails, prints junk or hangs gives its own reason; none changes the outcome and every number is null, never 0
oneReviewer();
for (const [mode, reason] of [['gemini', 'provider-not-claude'], ['fail', 'reader-failed'], ['junk', 'reader-bad-json'], ['hang', 'timeout']]) {
  setUsage(mode);
  if (mode === 'hang') process.env.CHANGE_THREAD_USAGE_TIMEOUT_MS = '700';
  const r = await runAsync('change', changePayload(repo));
  process.env.CHANGE_THREAD_USAGE_TIMEOUT_MS = '1500';
  dropWorktree(repo, r.result);
  same(r.result.outcome, 'completed', `the reader says ${mode}: the run still completes`);
  const rows = usageOf(r.runId);
  same(rows.length, r.calls.length, `${mode}: one row per agent call`);
  for (const x of rows) {
    same(numbers(x), [null, null, null, null, null, null, null, null, reason, false], `${mode}: ${x.stage} is null with its reason`);
  }
  const t = totalOf(r.runId)[0];
  same([t.stages, t.stages_null, t.null_reasons], [rows.length, rows.length, { [reason]: rows.length }], `${mode}: the total names the nulls`);
}
bothReviewers();
setUsage('ok');

// 4. a run that ends early writes a total with no stages; a failing review still writes the full total
process.env.SEAT_MODELS_PATH = '/nonexistent/models.json';
const early = await runAsync('change', changePayload(repo));
same(early.result.outcome, 'config-failed', 'an early end');
bothReviewers();
same(totalOf(early.runId).map((x) => [x.stages, x.cost_total_usd]), [[0, 0]], 'an early end writes a zero-stage total');
script.reply = (name) => (name.startsWith('diff-review-neon') ? 'VERDICT: FAIL\nnope' : passReply(name));
const failed = await runAsync('change', changePayload(repo));
dropWorktree(repo, failed.result);
script.reply = passReply;
same(failed.result.outcome, 'review-failed', 'a failing review');
same(totalOf(failed.runId).map((x) => x.stages), [usageOf(failed.runId).length], 'a failing review still writes its total');

// 5. a replay rebuilds the ledger from the journal: the stages run before the stop are counted once, and the total covers both passes
const rp = changePayload(repo);
script.suspendAt = (n) => n === 'implement';
try { await runAsync('change', rp, 'sc-replay'); fail('the run did not suspend'); } catch (e) { if (!e || e.suspended !== true) throw e; }
script.suspendAt = null;
const journal = JSON.parse(JSON.stringify(script.journal));
const outcomes = JSON.parse(JSON.stringify(script.agentOutcomes));
const before = usageOf('sc-replay').length;
if (before < 3) fail(`expected usage rows for explore and the plan checks before the stop, got ${before}`);
script.replayJournal = journal;
script.agentReplay = outcomes;
let replayed;
try { replayed = await runAsync('change', rp, 'sc-replay'); } finally { script.replayJournal = null; script.agentReplay = null; }
dropWorktree(repo, replayed.result);
const stages = usageOf('sc-replay').map((x) => x.stage);
same(new Set(stages).size, stages.length, 'a replay writes no stage row twice');
same(totalOf('sc-replay').map((x) => x.stages), [stages.length], 'the total covers the stages of both passes');
console.log(JSON.stringify({ ok: true }));
});
"""


STAGE_LIMITS = r"""
runScenario(async () => {
// workflow_clients/stage-limits.ts, loaded by the workflow loader. The 14 values are written here a third time, as plain numbers: a limit changes only when this table says so.
const want = { explore: 15, planCheck: 10, revise: 15, prepare: 5, implement: 30, slice: 30, checkin: 15, diffReview: 15, closeoutReview: 15, fix: 30, assess: 15, vouchRead: 20, vouchRepair: 20, vouchSecondRead: 20 };
for (const [key, minutes] of Object.entries(want)) {
  const lim = stageLimitsMod.stageLimit(key);
  same([lim.minutes, lim.timeout, lim.ms], [minutes, `${minutes} minutes`, minutes * 60000], `stage ${key}`);
  same(lim.line, `Time limit: ${minutes} minutes for this stage, with no extension. All ${minutes} were left when the stage started. No run-wide deadline shortens it.`, `stage ${key} line`);
}
let threw = '';
try { stageLimitsMod.stageLimit('nope'); } catch (e) { threw = String(e.message); }
if (!threw.includes('unknown stage nope')) fail(`an unknown stage must throw, got "${threw}"`);
// a builder is told to start no new suite 5 minutes before its limit: 30 gives 25
same([stageLimitsMod.suiteStopMinutes(stageLimitsMod.stageLimit('implement')), stageLimitsMod.suiteStopMinutes(stageLimitsMod.stageLimit('fix'))], [25, 25], 'suite stop minutes');
// the table in the harness (EXPECTED_STAGE_LIMITS) has the same 14 keys, so no stage escapes the per-call check
same(EXPECTED_STAGE_LIMITS.map(([, k, m]) => [k, m]).sort(), Object.entries(want).sort(), 'the per-call table and this table agree');
console.log(JSON.stringify({ ok: true }));
});
"""


NOTIFY = r"""
runScenario(async () => {
const repo = newRepo();
const NOTE = 'thread-for-the-coordinator';
// A run-end notice is one `t3 thread send <thread> -` whose stdin starts "[change · <run>] ended: <outcome>."
const endNotices = (name) => sends().filter((s) => s.stdin.startsWith(`[change · ${name}] ended:`));
function expectNotice(what, runOut, outcome, thread = NOTE) {
  if (!String(runOut.result.outcome).startsWith(outcome)) fail(`${what}: expected outcome ${outcome}, got ${JSON.stringify(runOut.result)}`);
  const n = endNotices(runOut.result.name);
  if (n.length !== 1) fail(`${what}: expected one run-end notice, got ${n.length}`);
  same(n[0].args, ['thread', 'send', thread, '-'], `${what}: the notice goes to the thread, message on stdin`);
  if (!n[0].stdin.includes(`ended: ${runOut.result.outcome}.`)) fail(`${what}: notice does not say the outcome: ${n[0].stdin}`);
}

// each way the run can end sends one notice to the thread it was given
const completed = await runAsync('change', changePayload(repo, { notifyThreadId: NOTE }));
dropWorktree(repo, completed.result);
expectNotice('completed', completed, 'completed');
if (!completed.result.worktreePath || !endNotices(completed.result.name)[0].stdin.includes(`Worktree: ${completed.result.worktreePath}`)) fail('the completed notice does not name the worktree');

script.reply = (name) => (name.startsWith('diff-review') ? 'VERDICT: FAIL' : passReply(name));
// a failing review is a churn stop now: the first round fixes, the second judge call (no progress) asks the owner, who aborts
script.answer = (name) => (name.startsWith('repair-stop') ? 'abort' : 'approve');
const reviewFailed = await runAsync('change', changePayload(repo, { notifyThreadId: NOTE }));
dropWorktree(repo, reviewFailed.result);
expectNotice('review-failed', reviewFailed, 'review-failed');
script.reply = passReply;
script.answer = () => 'approve';

execFileSync('git', ['-C', repo, 'branch', 'taken'], { stdio: 'ignore' });
expectNotice('worktree-failed', await runAsync('change', changePayload(repo, { notifyThreadId: NOTE, branch: 'taken' })), 'worktree-failed');

const verifyFailed = await runAsync('change', changePayload(repo, { notifyThreadId: NOTE, verifyCommand: 'exit 3' }));
dropWorktree(repo, verifyFailed.result);
expectNotice('verify-failed', verifyFailed, 'verify-failed');

script.answer = () => 'stop'; // `revise` now sends the plan back to the planner, so a run that always answered it would never end
expectNotice('rejected', await runAsync('change', changePayload(repo, { notifyThreadId: NOTE, bar: 'shared' })), 'rejected');
script.answer = () => 'approve';

process.env.SEAT_MODELS_PATH = '/nonexistent/models.json';
expectNotice('config-failed', await runAsync('change', changePayload(repo, { notifyThreadId: NOTE })), 'config-failed');
process.env.SEAT_MODELS_PATH = modelsPath;

// no notifyThreadId in the payload: the environment's Coordinator thread is used
const fromEnv = await runAsync('change', changePayload(repo));
dropWorktree(repo, fromEnv.result);
expectNotice('env thread', fromEnv, 'completed', 'coord-thread');

// no thread id anywhere: the run stops before any agent starts and says so
const savedEnv = process.env.AGENT_COORDINATOR_THREAD_ID;
delete process.env.AGENT_COORDINATOR_THREAD_ID;
const noThread = await runAsync('change', changePayload(repo, { name: 'no-thread' }));
process.env.AGENT_COORDINATOR_THREAD_ID = savedEnv;
same(noThread.result.outcome, 'notify-thread-failed', 'a run with no Coordinator thread id stops');
if (noThread.calls.length !== 0) fail(`an agent started although there was no Coordinator thread: ${JSON.stringify(noThread.calls.map((c) => c.name))}`);
if (!logRows().some((r) => r.run === 'no-thread' && r.stage === 'end' && r.outcome === 'notify-thread-failed')) fail('notify-thread-failed is not logged as the end row');
if (endNotices('no-thread').length !== 0) fail('a notice was sent with no thread');

// a notice that cannot be delivered never changes what the run reports, and the failure is logged
setSendMode('fail');
const lost = await runAsync('change', changePayload(repo, { name: 'notice-lost', notifyThreadId: NOTE }));
dropWorktree(repo, lost.result);
setSendMode('ok');
if (lost.result.outcome !== 'completed') fail(`a failed notice masked the real outcome: ${JSON.stringify(lost.result)}`);
const lostRow = logRows().find((r) => r.run === 'notice-lost' && r.stage === 'ask-owner' && r.outcome === 'notify-failed');
if (!lostRow) fail('a failed notice is not logged as notify-failed');
if (!String(lostRow.detail).includes('t3 exit 1')) fail(`a failed notice row says why: ${JSON.stringify(lostRow)}`);
const sent = logRows().find((r) => r.run === completed.result.name && r.stage === 'ask-owner' && r.outcome === 'run-end-notified');
if (!sent || sent.runOutcome !== 'completed') fail(`a delivered notice is not logged as run-end-notified: ${JSON.stringify(sent)}`);
console.log(JSON.stringify({ ok: true }));
});
"""


SLICES = r"""
runScenario(async () => {
const repo = newRepo();
const gitIn = (dir, ...args) => execFileSync('git', ['-C', dir, ...args], { encoding: 'utf8' });
const names = (calls, prefix) => calls.filter((c) => c.name.startsWith(prefix)).map((c) => c.name);
const slicePair = [{ name: 'API', goal: 'build the api' }, { name: 'UI', goal: 'build the ui' }];
// What a slice builder does: write a file in the worktree the agent was given (and commit it, unless told to leave it).
function builds(files, { commit = true } = {}) {
  script.reply = (name, opts, ctx) => {
    if (name.startsWith('implement-slice-')) {
      const dir = ctx.worktreePath;
      const key = name.slice('implement-slice-'.length);
      for (const [file, text] of Object.entries(files[key] || {})) fs.writeFileSync(path.join(dir, file), text);
      if (commit) { gitIn(dir, 'add', '-A'); gitIn(dir, 'commit', '-m', `slice ${key}`); }
      return `built ${key}`;
    }
    return passReply(name);
  };
}
const sliceWorktrees = (calls) => calls.filter((c) => c.name.startsWith('implement-slice-')).map((c) => c.worktreePath);

// no slices, and one slice: the single builder in the run's worktree, as before
for (const slices of [undefined, [], [slicePair[0]]]) {
  script.reply = passReply;
  const before = allCalls.length;
  const r = await runAsync('change', changePayload(repo, slices === undefined ? {} : { slices }));
  dropWorktree(repo, r.result);
  same(names(r.calls, 'implement'), ['implement'], `slices ${JSON.stringify(slices)}: one builder`);
  if (r.result.outcome !== 'completed') fail(`slices ${JSON.stringify(slices)}: ${JSON.stringify(r.result)}`);
  same(r.calls.find((c) => c.name === 'implement').worktreePath, r.result.worktreePath, 'the single builder works in the run worktree');
  if (names(r.calls, 'prepare-run-branch').length) fail(`slices ${JSON.stringify(slices)}: the run branch comes from the one builder, no prepare call`);
}

// two slices that touch different files: built in their own worktrees, in parallel, merged into the run's branch before verify and review
builds({ '1-api': { 'api.txt': 'api\n' }, '2-ui': { 'ui.txt': 'ui\n' } });
const allBefore = allCalls.length;
const ok = await runAsync('change', changePayload(repo, { slices: slicePair, verifyCommand: 'test -f api.txt && test -f ui.txt' }));
same(names(ok.calls, 'implement'), ['implement-slice-1-api', 'implement-slice-2-ui'], 'one builder per slice, no whole-change builder');
if (ok.result.outcome !== 'completed') fail(`two clean slices: ${JSON.stringify(ok.result)}`);
for (const c of ok.calls.filter((x) => x.name.startsWith('implement-slice-'))) if (!c.opts.brief.includes(`agent-report '${c.opts.title.split(': ').pop()}' '${c.name}' builder "one line"`)) fail(`${c.name}: the slice brief carries the report line with the run name and its own stage: ${c.opts.brief}`);
const dirs = sliceWorktrees(ok.calls);
if (new Set(dirs).size !== 2 || dirs.includes(ok.result.worktreePath)) fail(`each slice needs its own worktree apart from the run's: ${JSON.stringify(dirs)}`);
for (const d of dirs) if (!fs.existsSync(d)) fail(`slice worktree ${d} is T3's to clean, not the workflow's: it must still be there`);
// the run branch exists before any slice starts: a builder call that changes nothing makes it, and each slice branches from it in a worktree T3 makes
same(names(ok.calls, 'prepare-run-branch'), ['prepare-run-branch'], 'one run-branch call');
for (const c of ok.calls.filter((x) => x.name.startsWith('implement-slice-'))) {
  for (const want of ['The workflow runs the approved command', 'on the exact committed tree', 'and records the receipt.', `Report any blocker for ${ok.result.name} with the report line above`]) if (!c.opts.brief.includes(want)) fail(`${c.name} brief lacks "${want}"`);
  if (!c.opts.brief.includes('Do not select or run tests or suites.') || /Pick the suites|test-changed|suite-receipt|run-and-wake/.test(c.opts.brief)) fail(`${c.name} brief selects or runs a suite: the host proves the tree`);
}
const prep = ok.calls.find((c) => c.name === 'prepare-run-branch');
same([prep.opts.workspace.type, prep.opts.workspace.baseRef, prep.opts.workspace.branch, prep.opts.workspace.startFromOrigin], ['worktree', 'HEAD', ok.result.branch, undefined], 'the run branch worktree');
same(prep.opts.model, modelOf(seatModels.builder_small), 'the run branch is made by the cheap builder');
for (const c of ok.calls.filter((x) => x.name.startsWith('implement-slice-'))) {
  same([c.opts.workspace.type, c.opts.workspace.baseRef], ['worktree', ok.result.branch], `${c.name} branches from the run branch`);
  if (!c.opts.workspace.branch.startsWith(`${ok.result.branch}-slice-`)) fail(`${c.name} slice branch: ${c.opts.workspace.branch}`);
}
same(ok.calls.map((c) => c.name).indexOf('prepare-run-branch') < ok.calls.map((c) => c.name).indexOf('implement-slice-1-api'), true, 'the run branch is made before the first slice');
same(allCalls.slice(allBefore).map((c) => c.concurrency), ['unbounded', 'unbounded', 'unbounded'], 'intent reviewers, slice builders and diff reviewers each run together');
same(allCalls.slice(allBefore).map((c) => c.n), [2, 2, 2], 'two of each');
for (const f of ['api.txt', 'ui.txt']) if (!fs.existsSync(path.join(ok.result.worktreePath, f))) fail(`${f} did not reach the run's worktree`);
if (gitIn(ok.result.worktreePath, 'log', '--merges', '--oneline').trim().split('\n').length !== 2) fail('each slice should come in by a --no-ff merge commit');
const kept = gitIn(repo, 'branch', '--list', '*-slice-*').trim().split('\n').filter(Boolean);
if (kept.length !== 2) fail(`slice branches are never deleted by the workflow, found: ${JSON.stringify(kept)}`);
const names2 = logRows().filter((r) => r.run === ok.result.name).map((r) => `${r.stage}:${r.outcome}`);
for (const want of ['worktree-resolve:resolved', 'merge-slices:merged', 'verify:passed']) if (!names2.includes(want)) fail(`log lacks ${want}: ${names2.join(', ')}`);
dropWorktree(repo, ok.result);

// the way back: parallel false builds and reviews one after another and gets the same result
builds({ '1-api': { 'api2.txt': 'api\n' }, '2-ui': { 'ui2.txt': 'ui\n' } });
const seqBefore = allCalls.length;
const seq = await runAsync('change', changePayload(repo, { slices: slicePair, parallel: false }));
dropWorktree(repo, seq.result);
if (seq.result.outcome !== 'completed') fail(`parallel false: ${JSON.stringify(seq.result)}`);
if (allCalls.length !== seqBefore) fail('parallel: false must not call Effect.all');

// builder left its work uncommitted: the merge step commits it rather than dropping it
builds({ '1-api': { 'api3.txt': 'api\n' }, '2-ui': { 'ui3.txt': 'ui\n' } }, { commit: false });
const dirty = await runAsync('change', changePayload(repo, { slices: slicePair }));
if (dirty.result.outcome !== 'completed') fail(`uncommitted slice work: ${JSON.stringify(dirty.result)}`);
for (const f of ['api3.txt', 'ui3.txt']) if (!fs.existsSync(path.join(dirty.result.worktreePath, f))) fail(`${f} was dropped`);
dropWorktree(repo, dirty.result);

// two slices that edit the same file differently: fail closed, no verify, no review, no slice worktree left, merge aborted, slice branches kept
builds({ '1-api': { 'README.md': 'api version\n' }, '2-ui': { 'README.md': 'ui version\n' } });
const bad = await runAsync('change', changePayload(repo, { slices: slicePair, notifyThreadId: 'thread-x' }));
if (bad.result.outcome !== 'slice-merge-conflict') fail(`conflicting slices: ${JSON.stringify(bad.result)}`);
if (names(bad.calls, 'diff-review').length !== 0) fail('a conflicting merge must not reach review');
for (const d of sliceWorktrees(bad.calls)) if (!fs.existsSync(d)) fail(`slice worktree ${d} must be left to T3 after a conflict, with its work`);
if (gitIn(bad.result.worktreePath, 'status', '--porcelain').trim()) fail('the run worktree is left mid-merge');
if (!gitIn(repo, 'branch', '--list', '*-slice-*').includes('slice-')) fail('slice branches should be kept after a conflict so no work is lost');
if (!bad.result.summary.includes('slice branches kept')) fail(`summary should name the kept branches: ${bad.result.summary}`);
if (sends().filter((x) => x.stdin.startsWith(`[change · ${bad.result.name}] ended: slice-merge-conflict`)).length !== 1) fail('a conflict still sends the one notice');
const conflictRows = logRows().filter((r) => r.run === bad.result.name).map((r) => `${r.stage}:${r.outcome}`);
for (const want of ['merge-slices:slice-merge-conflict', 'end:slice-merge-conflict']) if (!conflictRows.includes(want)) fail(`log lacks ${want}: ${conflictRows.join(', ')}`);
if (conflictRows.some((r) => r.startsWith('verify:'))) fail('verify ran after a conflict');
if (!bad.result.summary.includes('CONFLICT (content)') || !bad.result.summary.includes('README.md')) fail(`summary should name the conflicting file: ${bad.result.summary}`);
dropWorktree(repo, bad.result);

// three slices, the first two conflict and the third leaves a new file uncommitted: the third's work is committed on its kept branch, not lost with its worktree
const slicesOf3 = [...slicePair, { name: 'Docs', goal: 'write the docs' }];
script.reply = (name, opts, ctx) => {
  if (name.startsWith('implement-slice-')) {
    const dir = ctx.worktreePath;
    const key = name.slice('implement-slice-'.length);
    const mine = { '1-api': ['README.md', 'api version\n'], '2-ui': ['README.md', 'ui version\n'], '3-docs': ['DOCS.md', 'docs\n'] }[key];
    fs.writeFileSync(path.join(dir, mine[0]), mine[1]);
    if (key !== '3-docs') { gitIn(dir, 'add', '-A'); gitIn(dir, 'commit', '-m', `slice ${key}`); }
    return `built ${key}`;
  }
  return passReply(name);
};
const bad3 = await runAsync('change', changePayload(repo, { slices: slicesOf3 }));
if (bad3.result.outcome !== 'slice-merge-conflict') fail(`three slices, two conflicting: ${JSON.stringify(bad3.result)}`);
const docsBranch = gitIn(repo, 'branch', '--list', '*-3-docs').trim().replace(/^[*+]?\s*/, '');
if (!docsBranch) fail('the third slice branch should be kept');
if (!gitIn(repo, 'ls-tree', '-r', '--name-only', docsBranch).split('\n').includes('DOCS.md')) fail('slice 3 DOCS.md was lost: it must be committed on its kept branch');
if (gitIn(repo, 'status', '--porcelain', '--untracked-files=no').trim().includes('DOCS.md')) fail('DOCS.md should not be pending anywhere');
dropWorktree(repo, bad3.result);

// T3 loses a worktree: no entry in `git worktree list` for the branch. The run ends worktree-failed (one builder) or slice-worktree-failed (slices); nothing is verified or reviewed
script.loseWorktree = (name) => name === 'implement';
let lost = await runAsync('change', changePayload(repo, {}));
same(lost.result.outcome, 'worktree-failed', 'a run worktree T3 does not list');
if (lost.calls.some((c) => /^(checkin|diff-review|verify)/.test(c.name))) fail('a run with no worktree was reviewed');
if (!logRows().some((x) => x.run === lost.result.name && x.stage === 'worktree-resolve' && x.outcome === 'missing')) fail('a missing worktree is not logged worktree-resolve:missing');
script.loseWorktree = (name) => name === 'implement-slice-2-ui';
builds({ '1-api': { 'api9.txt': 'api\n' }, '2-ui': { 'ui9.txt': 'ui\n' } });
lost = await runAsync('change', changePayload(repo, { slices: slicePair }));
same(lost.result.outcome, 'slice-worktree-failed', 'a slice worktree T3 does not list');
if (lost.calls.some((c) => /^(checkin|diff-review|verify)/.test(c.name))) fail('a run with a lost slice worktree was reviewed');
if (!logRows().some((x) => x.run === lost.result.name && x.stage === 'end' && x.outcome === 'slice-worktree-failed')) fail('no slice-worktree-failed end row');
script.loseWorktree = null;
// the stage limits shown to a slice run's agents (check 2 of the plan runs on every call); the slice stage's rows carry its limit
expectLimitsSeen(['prepare', 'slice'], 'slices');
limitRows('implement-slices', 1800000, 'slices');
console.log(JSON.stringify({ ok: true }));
});
"""


INTENT = r"""
runScenario(async () => {
const repo = newRepo();
const INTENT = 'OWNER-INTENT-SENTINEL-F1-4';
const checkRows = (name) => logRows().filter((r) => r.workflow === 'change' && r.run === name && /^check-plan(-retry)?$/.test(r.stage));

// change: every way `agent-check intent` can answer maps to one of passed, warn, blocked, error, and the outcome is logged. It now blocks:
// a refusal (blocked, or a repeat refusal `let-through`) is a plan blocker, not the end of the run: the reviewers run, the planner revises once, the refusal (this fake check refuses every call) stands,
// the stub churn judge says churn, and the owner is asked (the default answer is not an override, so the run ends plan-failed); `counted` (a flagged drop in shadow mode) goes the same way.
// Only `error` (could not run, unreadable answer) is let through, logged and noted for the builder.
const REFUSAL = 'agent-check intent refused the plan: it may have dropped part of the Owner Intent';
const churnCallsFile = path.join(tmpRoot, 'churn-bin', 'churn-calls.jsonl');
const expected = {
  pass: ['passed', 'completed'], 'skipped-off': ['passed', 'completed'],
  counted: ['warn', 'plan-failed'], 'let-through': ['warn', 'plan-failed'], refused: ['blocked', 'plan-failed'],
  'error-let-through': ['error', 'completed'], invalid: ['error', 'completed'], exit1: ['error', 'completed'], garbage: ['error', 'completed'],
};
for (const [mode, [outcome, ends]] of Object.entries(expected)) {
  setIntentMode(mode);
  const payload = changePayload(repo, { ownerIntent: INTENT });
  asks.length = 0;
  fs.writeFileSync(churnCallsFile, '');
  const r = await runAsync('change', payload);
  dropWorktree(repo, r.result);
  same(r.result.outcome, ends, `${mode}: how the run ends`);
  const rows = checkRows(payload.name);
  same(rows.map((x) => x.outcome), outcome === 'error' ? ['error', 'error'] : [outcome], `${mode}: logged outcome (an error is retried once)`);
  const built = r.calls.find((c) => c.name === 'implement');
  if (ends === 'completed') {
    const noted = built.opts.brief.includes('agent-check intent:');
    if (noted !== (outcome === 'error')) fail(`${mode} (${outcome}): builder note present=${noted}`);
  } else if (built) fail(`${mode}: the builder started although the run ended as ${ends}`);
  if (mode === 'counted' || mode === 'let-through' || mode === 'refused') {
    // the fake check answers `${mode}` on every call and the reviewers pass, so the only blocker is agent-check's own: one revise round, the same checks again, then the stub judge says churn
    same(r.calls.map((c) => c.name), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'revise-plan-r1', 'plan-check-opus-r1', 'plan-check-neon-r1'], `${mode}: reviewers run, one auto-revise, then the same checks again`);
    same(asks.map((a) => a.name), ['plan-blockers'], `${mode}: flagged twice, so the owner is asked`);
    if (logRows().filter((x) => x.run === payload.name && x.stage === 'check-plan-r1').length !== 1) fail('the second look is logged');
    const title = asks[0].opts.title;
    const refusal = mode !== 'counted';
    // a refusal is one blocker with its own text; a `let-through` refusal also has outcome warn and must not be counted a second time as a flagged drop
    if (title.includes(REFUSAL) !== refusal) fail(`${mode}: the question ${refusal ? 'lacks' : 'has'} the refusal text: ${title}`);
    if (title.includes('flagged a possible drop') === refusal) fail(`${mode}: the question has the wrong plain-warn text: ${title}`);
    if (!title.includes('1 blocker(s)')) fail(`${mode}: not exactly one blocker: ${title}`);
    const sent = fs.readFileSync(churnCallsFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(JSON.parse(l).input));
    same(sent.map((c) => c.rounds.map((x) => x.round)), [[0, 1]], `${mode}: the churn judge got rounds 0 and 1`);
    for (const rd of sent[0].rounds) same(rd.findings.length, 1, `${mode}: round ${rd.round} reaches the churn judge as exactly one finding: ${JSON.stringify(rd.findings)}`);
    if (!sent[0].rounds[0].findings[0].includes(refusal ? 'refused the plan' : 'flagged a possible drop')) fail(`${mode}: the churn finding is wrong: ${sent[0].rounds[0].findings[0]}`);
    if (refusal && !r.calls.find((c) => c.name === 'revise-plan-r1').opts.brief.includes(REFUSAL)) fail(`${mode}: the planner is not told of the refusal`);
  }
}
// no ownerIntent, or only blanks: the check is not run and no step is journaled for it
const before = intentCalls().length;
for (const ownerIntent of [undefined, '   \n']) {
  const payload = changePayload(repo, ownerIntent === undefined ? {} : { ownerIntent });
  const r = await runAsync('change', payload);
  dropWorktree(repo, r.result);
  same(checkRows(payload.name), [], 'no check row without an owner intent');
}
same(intentCalls().length, before, 'agent-check intent was not called without an owner intent');

// the client: a command that hangs is an error after its timeout, and while it runs the event loop keeps turning
const client = loadTs(path.join(process.argv[6], 'intent-check.ts'), globals);
const slow = fakeBin('slow-intent', 'exec sleep infinity');   // only the client's own timeout ends it
const hung = await client.runAgentCheckIntent({ bin: slow, ownerIntent: 'x', delivered: 'y', turnKey: 'k', timeoutMs: 300 });
same(hung, { outcome: 'error', detail: 'could not run (missing binary or timeout)', error: 'timed out' }, 'a hung agent-check');
// The command says it is running, then waits to be let go: the event loop must turn while it does. A client that blocked the loop would never get
// to the release below, and the harness's hang guard fails the test.
const held = heldCommand('wait-intent', 'echo "intent-preservation: pass"');
const pendingCheck = client.runAgentCheckIntent({ bin: held.bin, ownerIntent: 'x', delivered: 'y', turnKey: 'k' });
await held.running();
await loopTurns(20);   // twenty turns of the event loop with the command still waiting
held.release();
const waited = await pendingCheck;
same(waited.outcome, 'passed', 'a slow agent-check that passes');
const leftovers = fs.readdirSync(os.tmpdir()).filter((n) => n.startsWith('agent-check-intent-'));
same(leftovers.length, 0, 'the client removes its temp files');

// the client reads a plan refusal's second line: the index goes in `detail`, the quoted text in `quote`; a refusal without it is just `refused`, and nothing else carries the text
const refusal1 = 'agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off';
same(client.classifyIntentResult({ code: 2, stdout: '', stderr: `${refusal1}\nrefused requirement 7/18 (0.97) "Keep the "quoted" part, 100% of it"\n` }), { outcome: 'blocked', detail: 'requirement 7 of 18 (0.97)', quote: 'Keep the "quoted" part, 100% of it' }, 'a named refusal');
same(client.classifyIntentResult({ code: 2, stdout: '', stderr: `${refusal1}\n` }), { outcome: 'blocked', detail: 'refused' }, 'an unnamed refusal');
same(client.classifyIntentResult({ code: 2, stdout: '', stderr: 'agent-check: unapproved model\nrefused requirement 7/18 (0.97) "x"\n' }), { outcome: 'error', detail: 'invalid-arg', error: 'agent-check: unapproved model\nrefused requirement 7/18 (0.97) "x"' }, 'a line that is not a refusal (the cause is the whole trimmed stderr when there is no error: line)');
same(client.classifyIntentResult({ code: 0, stdout: 'intent-preservation: pass\n', stderr: '' }), { outcome: 'passed', detail: 'pass' }, 'a pass has no quote');

// merge-gate: the stand-in gh gives the PR's files and the verify read; the stand-in records merges. Every run carries the change record the gate now requires.
const intentFile = path.join(tmpRoot, 'owner-intent.txt');
fs.writeFileSync(intentFile, INTENT);
const PR = 'https://github.com/cartwmic/scratch/pull/7';
const SPR = 'https://github.com/cartwmic/dotfiles/pull/7'; // a shared repo
const gateRows = () => logRows().filter((r) => r.workflow === 'merge-gate' && r.prUrl === PR && r.action === 'check-plan');
const recordFor = (extra) => writeRecord(extra.intentFile && fs.existsSync(extra.intentFile) ? { intentFile: extra.intentFile, intentSha: sha256(fs.readFileSync(extra.intentFile, 'utf8')) } : extra.intentFile ? { intentFile: extra.intentFile, intentSha: 'f'.repeat(64) } : {});
const gate = async (extra, mode = 'pass') => {
  setIntentMode(mode);
  clearMerges();
  asks.length = 0;
  const { bar, ...rest } = extra; // a scenario's way to say which repo: the bar comes from the PR's repo, never from the payload
  const gateRepo = newRepo(); if (bar === 'shared') setBar(gateRepo, 'shared');  // the PR's repo: origin is the PR's repo, so the bar matches it
  return (await runAsync('merge-gate', { project: '/tmp', projectPath: gateRepo, prUrl: bar === 'shared' ? SPR : PR, changeRecord: recordFor(rest), ...rest })).result;
};

// no intentFile: no check, the merge goes ahead. An intentFile that is named and does not exist now blocks: it used to be skipped.
let callsAt = intentCalls().length;
same(await gate({}), { merged: true, outcome: 'merged', prUrl: PR }, 'merge without an intentFile');
const missing = await gate({ intentFile: path.join(tmpRoot, 'no-such-file') });
same([missing.merged, missing.outcome], [false, 'blocked: change-record'], 'a named intent file that does not exist blocks');
same(intentCalls().length, callsAt, 'agent-check intent was not called without an existing intentFile');

// pass, warn and error let the merge go ahead and are logged; blocked stops it before anything is merged
const ran = [];
for (const [mode, outcome] of Object.entries({ pass: 'passed', counted: 'warn', 'error-let-through': 'error' })) {
  const before = gateRows().length;
  same(await gate({ intentFile }, mode), { merged: true, outcome: 'merged', prUrl: PR }, `merge-gate with ${mode}`);
  same(gateRows().slice(before).map((r) => r.outcome), [outcome], `merge-gate logged ${mode}`);
  same(mergeList(), ['merge'], `${mode}: merged once`);
  ran.push(outcome);
}
same(intentCaptured('messages'), INTENT, 'merge-gate gave agent-check the intent file text');
same(intentCaptured('delivered'), 'src/a.ts | +3 -1\nREADME.md | +2 -0', 'merge-gate gave agent-check the PR files');
if (!intentCalls().pop().includes(`--turn-key merge-gate:${PR}`)) fail('merge-gate turn key is not scoped to the PR');
// merge-gate stays on the delivered check: none of its calls passes --kind, and none of change's calls so far lacks it
if (intentCalls().filter((l) => l.includes('--turn-key merge-gate:')).some((l) => l.includes('--kind'))) fail('merge-gate passed --kind to agent-check intent');
if (intentCalls().filter((l) => l.includes('--turn-key change:')).some((l) => !l.includes('--kind plan'))) fail('a change check did not pass --kind plan');
const blockedBefore = gateRows().length;
same(await gate({ intentFile }, 'refused'), { merged: false, outcome: 'plan-blocked', prUrl: PR }, 'a refusal stops the merge');
same(mergeList(), [], 'a refused PR was never merged');
same(gateRows().slice(blockedBefore).map((r) => r.outcome), ['blocked'], 'the refusal is logged');
// on a shared repo the check comes before the question to the owner, so a blocked PR is never offered for approval
same(await gate({ intentFile, bar: 'shared' }, 'refused'), { merged: false, outcome: 'plan-blocked', prUrl: SPR }, 'a refusal on a shared repo');
same(asks.length, 0, 'the owner was not asked to approve a PR that agent-check refused');
script.answer = () => 'merge';
same(await gate({ intentFile, bar: 'shared' }, 'pass'), { merged: true, outcome: 'merged', prUrl: SPR }, 'a pass on a shared repo goes on to the owner');
same(asks.map((a) => a.name), ['approve-merge'], 'the owner was asked after the check passed');
// a PR whose files cannot be read is an error (logged), not a block
setGh({ pr: { files: [] } });
const emptyBefore = gateRows().length;
same(await gate({ intentFile }), { merged: true, outcome: 'merged', prUrl: PR }, 'an unreadable diff does not block');
same(gateRows().slice(emptyBefore).map((r) => [r.outcome, r.detail]), [['error', 'diff stat unavailable']], 'an unreadable diff is logged as an error');
console.log(JSON.stringify({ ok: true }));
});
"""


# #1578: a run whose builder already made its branch and worktree is resumed (T3 re-runs the failed builder step, and replays the body with a finished builder's options re-read).
RESUME = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const slicePair = [{ name: 'API', goal: 'build the api' }, { name: 'UI', goal: 'build the ui' }];
const listed = (dir, branch) => {
  let cur = '';
  let found = '';
  for (const line of gitIn(dir, 'worktree', 'list', '--porcelain').split('\n')) {
    if (line.startsWith('worktree ')) cur = line.slice('worktree '.length);
    else if (line === `branch refs/heads/${branch}`) found = cur;
  }
  return found;
};
const wsOf = (calls, name) => calls.find((c) => c.name === name).opts.workspace;
const real = (p) => fs.realpathSync(p);
const brief = (calls, name) => calls.find((c) => c.name === name).opts.brief;
// A crash: the builder commits in its worktree and then the server goes away (the stand-in's reply throws, so the run rejects with no result).
const crashes = (when, file) => (name, opts, ctx) => {
  if (when(name)) { writes(file, `${file}\n`)(name, opts, ctx); throw new Error(`T3 restarted in ${name}`); }
  return passReply(name);
};
// One pass of the run: the calls it made are read from agentCalls, because a pass that crashes returns no { calls }.
async function pass(payload, runId, journal, hooks = {}) {
  const before = agentCalls.length;
  script.replayJournal = journal;
  Object.assign(script, hooks);
  let error = null;
  let res = null;
  try { res = await runAsync('change', payload, runId); } catch (e) { error = e; }
  finally { script.replayJournal = null; script.agentReplay = null; script.suspendAt = null; }
  return { res, error, calls: agentCalls.slice(before), journal: JSON.parse(JSON.stringify(script.journal)) };
}
const historyOf = (dir, branch) => gitIn(dir, 'log', '--format=%s', branch).trim().split('\n');

// 1. a first run (and the slices run) passes `type: worktree`, as before
let p = changePayload(repo, {});
script.reply = passReply;
let first = await pass(p, 'resume-first-1', null);
same(first.error, null, 'a first run');
same(first.res.result.outcome, 'completed', 'a first run completes');
same(wsOf(first.calls, 'implement'), { type: 'worktree', baseRef: 'HEAD', branch: first.res.result.branch }, 'a first run: the builder makes the worktree');
dropWorktree(repo, first.res.result);
p = changePayload(repo, { slices: slicePair });
first = await pass(p, 'resume-first-2', null);
same(first.res.result.outcome, 'completed', 'a first slices run completes');
for (const n of ['prepare-run-branch', 'implement-slice-1-api', 'implement-slice-2-ui']) same(wsOf(first.calls, n).type, 'worktree', `a first slices run: ${n} makes its worktree`);
dropWorktree(repo, first.res.result);

// 2. one builder: the first pass commits a.txt and the server restarts; the resumed pass gets that worktree, keeps the commit and finishes
p = changePayload(repo, {});
script.reply = crashes((n) => n === 'implement', 'a.txt');
const crashed = await pass(p, 'resume-one', null);
if (!crashed.error || !String(crashed.error.message).includes('T3 restarted in implement')) fail(`run 1 should crash in the builder: ${crashed.error && crashed.error.message}`);
const branch = `change/${p.name.toLowerCase()}`;
const wtPath = listed(repo, branch);
if (!wtPath) fail(`the crashed run left no worktree for ${branch}: ${gitIn(repo, 'worktree', 'list')}`);
same(Object.keys(crashed.journal).includes('check-worktree-preconditions'), true, 'the precondition check is journaled, so a resume does not run it again');
script.reply = (name, opts, ctx) => (name === 'implement' ? writes('b.txt', 'b\n')(name, opts, ctx) : passReply(name));
const resumed = await pass(p, 'resume-one', crashed.journal);
same(resumed.error, null, `the resumed run: ${resumed.error && resumed.error.message}`);
same(resumed.res.result.outcome, 'completed', 'the resumed run completes');
same(wsOf(resumed.calls, 'implement'), { type: 'existing_worktree', worktreePath: wtPath }, 'the resumed builder gets the worktree git lists');
same(real(resumed.res.result.worktreePath), real(wtPath), 'the run goes on in the same folder');
const hist = historyOf(repo, branch);
for (const want of ['write a.txt', 'write b.txt']) if (!hist.includes(want)) fail(`the earlier commit was lost: ${hist.join(' | ')}`);
same(gitIn(repo, 'worktree', 'list', '--porcelain').split('\n').filter((l) => l === `branch refs/heads/${branch}`).length, 1, 'still one worktree for the branch');
if (!brief(resumed.calls, 'implement').includes(wtPath)) fail('the resumed builder brief should name its folder');
dropWorktree(repo, resumed.res.result);

// 3. slices, parallel (the default) and parallel false: slice 1 finished, slice 2 committed and crashed; every builder call gets its own existing worktree
for (const extra of [{}, { parallel: false }]) {
  const tag = JSON.stringify(extra);
  p = changePayload(repo, { slices: slicePair, ...extra });
  script.reply = (name, opts, ctx) => {
    if (name === 'implement-slice-1-api') return writes('api.txt', 'api\n')(name, opts, ctx);
    if (name === 'implement-slice-2-ui') { writes('ui.txt', 'ui\n')(name, opts, ctx); throw new Error('T3 restarted in the second slice'); }
    return passReply(name);
  };
  const c3 = await pass(p, `resume-slices-${tag}`, null);
  if (!c3.error) fail(`${tag}: the run should crash in a slice`);
  const runBranch = `change/${p.name.toLowerCase()}`;
  const want = { 'prepare-run-branch': listed(repo, runBranch), 'implement-slice-1-api': listed(repo, `${runBranch}-slice-1-api`), 'implement-slice-2-ui': listed(repo, `${runBranch}-slice-2-ui`) };
  for (const [n, d] of Object.entries(want)) if (!d) fail(`${tag}: no worktree left for ${n}`);
  script.reply = passReply;
  const r3 = await pass(p, `resume-slices-${tag}`, c3.journal);
  same(r3.error, null, `${tag}: the resumed slices run: ${r3.error && r3.error.message}`);
  same(r3.res.result.outcome, 'completed', `${tag}: the resumed slices run completes`);
  for (const [n, d] of Object.entries(want)) same(wsOf(r3.calls, n), { type: 'existing_worktree', worktreePath: d }, `${tag}: ${n} gets its own worktree`);
  const h3 = historyOf(repo, `${runBranch}-slice-2-ui`);
  if (!h3.includes('write ui.txt')) fail(`${tag}: the slice's earlier commit was lost: ${h3.join(' | ')}`);
  if (!historyOf(repo, runBranch).some((m) => m.startsWith('Merge'))) fail(`${tag}: the slices were not merged: ${historyOf(repo, runBranch).join(' | ')}`);
  dropWorktree(repo, r3.res.result);
}

// 4. a name taken by another run is still refused: a new run (its own journal) with a branch that exists ends worktree-failed / branch-exists, and no builder is called
p = changePayload(repo, {});
script.reply = crashes((n) => n === 'implement', 'a.txt');
const owner = await pass(p, 'resume-owner', null);
if (!owner.error) fail('the first run should crash');
script.reply = passReply;
const taken = await pass(changePayload(repo, { name: p.name }), 'resume-taken', null);
same(taken.error, null, 'a taken name ends the run, it does not throw');
same(taken.res.result.outcome, 'worktree-failed', 'a name another run holds is refused');
if (taken.calls.some((c) => c.name === 'implement' || c.name === 'prepare-run-branch')) fail('a refused name must not reach a builder');
if (!logRows().some((x) => x.run === p.name && x.stage === 'prepare-worktree' && x.outcome === 'branch-exists')) fail('the refusal is not logged as prepare-worktree:branch-exists');
dropWorktree(repo, { worktreePath: listed(repo, `change/${p.name.toLowerCase()}`) });

// 5. edge cases: a branch with no usable worktree of its own gets `type: worktree` (and fails as it does today); the repo's own folder is never handed out
const edge = newRepo();
for (const how of ['checked out in the repo itself', 'folder deleted']) {
  p = changePayload(edge, {});
  script.reply = crashes((n) => n === 'implement', 'a.txt');
  const c5 = await pass(p, `resume-edge-${how}`, null);
  if (!c5.error) fail(`${how}: the first run should crash`);
  const eb = `change/${p.name.toLowerCase()}`;
  const dir = listed(edge, eb);
  if (how === 'folder deleted') fs.rmSync(dir, { recursive: true, force: true });
  else { gitIn(edge, 'worktree', 'remove', '--force', dir); gitIn(edge, 'checkout', eb); }
  script.reply = passReply;
  const r5 = await pass(p, `resume-edge-${how}`, c5.journal);
  same(wsOf(r5.calls, 'implement').type, 'worktree', `${how}: no worktree of its own, so T3 is asked for one as before`);
  if (r5.calls.some((c) => c.opts.workspace && (c.opts.workspace.worktreePath === edge || c.opts.workspace.worktreePath === real(edge)))) fail(`${how}: the repo's own folder was handed to an agent`);
  if (how !== 'folder deleted') gitIn(edge, 'checkout', 'main');
}

// 6. a builder that already finished, on a plain replay: T3 evaluates its options again (the worktree exists by then) and does not run it. It is not run again, no worktree is added, the run goes on
p = changePayload(repo, {});
script.reply = passReply;
let seenImplement = false;
const s6 = await pass(p, 'resume-replay', null, { suspendAt: (n) => { if (n === 'implement') { seenImplement = true; return false; } return seenImplement; } });
if (s6.res) fail('run 1 should suspend after the builder');
const recorded = JSON.parse(JSON.stringify(script.agentOutcomes));
if (!recorded.implement) fail('the stand-in did not record the builder outcome');
const wtBefore = gitIn(repo, 'worktree', 'list', '--porcelain').split('\n').filter((l) => l.startsWith('worktree ')).length;
const r6 = await pass(p, 'resume-replay', s6.journal, { agentReplay: recorded });
same(r6.error, null, `the replayed run: ${r6.error && r6.error.message}`);
same(r6.res.result.outcome, 'completed', 'the replayed run completes');
const c6 = r6.calls.find((c) => c.name === 'implement');
same(c6.replayed, true, 'a finished builder is not run again');
same(c6.opts.workspace.type, 'existing_worktree', 'its options are read again and now name the worktree');
same(gitIn(repo, 'worktree', 'list', '--porcelain').split('\n').filter((l) => l.startsWith('worktree ')).length, wtBefore, 'the replay added no worktree');
dropWorktree(repo, r6.res.result);

// 7. a stale slice worktree with no run branch: a first slices run must be refused (branch-exists), never handed that worktree as `existing_worktree`
const stale = newRepo();
p = changePayload(stale, { slices: slicePair });
const staleBranch = `change/${p.name.toLowerCase()}-slice-old`;
const staleDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stale-slice-'));
fs.rmSync(staleDir, { recursive: true, force: true });
gitIn(stale, 'worktree', 'add', '-b', staleBranch, staleDir, 'HEAD');
script.reply = passReply;
const r7 = await pass(p, 'resume-stale-slice', null);
same(r7.error, null, 'a stale slice branch ends the run, it does not throw');
same(r7.res.result.outcome, 'worktree-failed', 'a leftover slice branch is refused on a first run');
if (r7.calls.some((c) => c.name === 'implement' || c.name === 'prepare-run-branch' || c.name.startsWith('implement-slice-'))) fail('a refused run must not reach a builder');
if (r7.calls.some((c) => c.opts.workspace && c.opts.workspace.type === 'existing_worktree')) fail('a stale slice worktree was handed to a builder');
if (!logRows().some((x) => x.run === p.name && x.stage === 'prepare-worktree' && x.outcome === 'branch-exists')) fail('the refusal is not logged as prepare-worktree:branch-exists');
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_GATE = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'OWNER-INTENT-GATE-SENTINEL';
const long = 'F'.repeat(2500);
const opusFixture = 'I used the review-plans skill. **Verdict: needs revision.** The plan is careful and close, but two problems remain.';
const neonFixture = `Requested model gemini-4-neon; the provider reported running gemini-4-neon-high.\n\nTests pass overall. ${long}\n**VERDICT: NEEDS REVISION** the plan misses X`;

// a reviewer that fails the plan: one auto-revise by the planner, the same checks again on the revised plan, then the run goes on
reset();
scripted({ 'explore-and-plan': validPlan('PLAN-V1'), 'revise-plan-r1': validPlan('PLAN-V2-REVISED'), 'plan-check-opus': opusFixture, 'plan-check-neon': neonFixture });
let p = changePayload(repo, { ownerIntent: INTENT_TEXT });
let r = await done(p);
same(r.result.outcome, 'completed', 'a revised plan that then passes');
same(names(r.calls), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'revise-plan-r1', 'plan-check-opus-r1', 'plan-check-neon-r1', 'implement', 'checkin-c1-opus', 'checkin-c1-neon', 'diff-review-opus', 'diff-review-neon'], 'agent order with one revise');
same(r.calls.find((c) => c.name === 'revise-plan-r1').opts.model, modelOf(seatModels.planner), 'the planner revises');
const brief = r.calls.find((c) => c.name === 'implement').opts.brief;
if (!brief.includes('PLAN-V2-REVISED') || brief.includes('PLAN-V1')) fail('the builder must get the revised plan');
if (!r.calls.find((c) => c.name === 'revise-plan-r1').opts.brief.includes(INTENT_TEXT)) fail('the revise brief lacks the Owner Intent');
same(asks.length, 0, 'no question when the revise fixes it');
const art = fs.readFileSync(artifactOf(p.name), 'utf8');
for (const want of ['PLAN-V2-REVISED', 'FAIL', 'the plan misses X', 'F'.repeat(2400), 'round 1', INTENT_TEXT === '' ? '' : sha256(INTENT_TEXT).slice(0, 12)]) if (!art.includes(want)) fail(`the artifact lacks ${want.slice(0, 40)}`);
if (!logRows().some((x) => x.run === p.name && x.stage === 'plan-gate' && x.outcome === 'passed-after-revise')) fail('the gate outcome is not logged');

// A revised plan may outgrow the configured model even when the original fit.
reset();
scripted({ 'plan-check-neon': neonFixture, 'revise-plan-r1': () => { setIntentMode('over-limit'); return validPlan('REVISED'); } });
const expanded = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
const escalated = expanded.calls.filter(c => c.name.startsWith('plan-check-') && c.opts.brief.includes('Use your tools to verify every owner requirement'));
same(names(escalated), ['plan-check-opus-r1', 'plan-check-neon-r1'], 'only the oversized revision alerts every plan reviewer');
same(expanded.result.outcome, 'completed', 'complete reviewer votes settle the oversized revision');

// still failing after the revise: the owner is asked, naming the artifact; stop ends the run before a worktree exists
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same([r.result.outcome, r.result.worktreePath], ['plan-failed', ''], 'a plan that still fails and the owner stops it');
same(asks.map((a) => a.name), ['plan-blockers'], 'asked once');
if (!asks[0].opts.title.includes(artifactOf(p.name)) || !asks[0].opts.title.includes('neon')) fail(`the blocker question must name the artifact and the reviewer: ${asks[0].opts.title}`);
same(asks[0].opts.choices.map((c) => [c.value, Boolean(c.requireReason)]), [['override', true], ['stop', false]], 'override needs a reason');
if (r.calls.some((c) => c.name === 'implement')) fail('the builder started after plan-failed');
if (!endRows(p.name).includes('plan-failed')) fail('no end row for plan-failed');
// the owner overrides with a reason: the run goes on and the record carries it
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'owner accepts the open point' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await runAsync('change', p);
same(r.result.outcome, 'completed', 'an override with a reason');
same(recordOf(r.result).intentOverride, { reason: 'owner accepts the open point' }, 'the record carries the override');
if (!fs.readFileSync(artifactOf(p.name), 'utf8').includes('Owner override')) fail('the artifact does not show the override');
if (!r.calls.find((c) => c.name === 'implement').opts.brief.includes('owner overrode the intent gate')) fail('the builder is not told of the override');
if (!logRows().some((x) => x.run === p.name && x.stage === 'plan-gate' && x.outcome === 'override')) fail('the override is not logged');
dropWorktree(repo, r.result);
// an override with no reason, or no answer, is not an override
for (const answer of [{ choice: 'override', reason: '  ' }, 'override']) {
  script.answer = (n) => (n === 'plan-blockers' ? answer : 'approve');
  script.reason = () => '';
  same((await done(changePayload(repo, { ownerIntent: INTENT_TEXT }))).result.outcome, 'plan-failed', `override with no reason: ${JSON.stringify(answer)}`);
}

// the plan loop has no cap of one: while the judge sees progress the planner keeps revising; the first churn (or a judge that cannot tell) asks the owner, naming why the loop stopped
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong', 'revise-plan-*': (n) => validPlan(`PLAN-${n}`) });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
queueChurn('progress', 'progress');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a plan that never passes ends when the judge sees churn');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1', 'revise-plan-r2', 'revise-plan-r3'], 'three revises while the judge sees progress');
same(names(r.calls).filter((n) => n.startsWith('plan-check-neon')), ['plan-check-neon', 'plan-check-neon-r1', 'plan-check-neon-r2', 'plan-check-neon-r3'], 'the reviewers look again after each revise');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.map((x) => x.round)]), [['plan', [0, 1]], ['plan', [0, 1, 2]], ['plan', [0, 1, 2, 3]]], 'the judge gets every plan round, the first review being round 0');
if (!churnInputs()[0].input.rounds[1].diff.includes('PLAN-revise-plan-r1')) fail('the judge was not shown what the revise changed');
if (!churnInputs()[0].input.rounds[0].findings.some((f) => f.includes('neon: still wrong'))) fail('the judge was not shown the findings');
same(asks.map((a) => a.name), ['plan-blockers'], 'one question, when the loop stops');
if (!asks[0].opts.title.includes('the repair loop stopped: churn: stub churn')) fail(`the question must say why the loop stopped: ${asks[0].opts.title}`);
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-round').map((x) => [x.kind, x.round, x.outcome]), [['plan', 1, 'progress'], ['plan', 2, 'progress'], ['plan', 3, 'churn']], 'every plan verdict is logged');
// a judge that cannot run is retried once; if the retry cannot run either, it is a stop, not a free pass, and the question says the judge did not run and gives the cause
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
queueChurn('error', 'error');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a judge that cannot run twice stops the plan loop');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1'], 'no second revise');
same(churnInputs().length, 2, 'the judge is called once and retried once');
if (!asks[0].opts.title.includes('the repair loop stopped: the churn judge did not run: HTTP 429 stub rate limit')) fail(`the question must say the judge did not run and carry the cause: ${asks[0].opts.title}`);
if (asks[0].opts.title.includes('churn judge says')) fail(`a judge that did not run must not read as a verdict: ${asks[0].opts.title}`);
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-round').map((x) => [x.kind, x.source, x.error ?? null, x.retry === true]), [['plan', 'error', 'HTTP 429 stub rate limit', false], ['plan', 'error', 'HTTP 429 stub rate limit', true]], 'the failed call and its retry are logged, with the cause');
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-stop').map((x) => [x.kind, x.outcome]), [['plan', 'judge-error']], 'the stop is logged as judge-error');
// a judge that errors once and then answers: the retry answers, the loop goes on, and no question is asked at that round
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong', 'revise-plan-*': (n) => validPlan(`PLAN-${n}`) });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
queueChurn('error', 'progress');
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1', 'revise-plan-r2'], 'the loop goes on to a second revise after the retry says progress');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.length]), [['plan', 2], ['plan', 2], ['plan', 3]], 'the error and its retry see the same rounds, then the next round is judged');
same(asks.map((a) => a.name), ['plan-blockers'], 'the only question is the one at round 3, where the judge says churn');
if (!asks[0].opts.title.includes('the repair loop stopped: churn: stub churn')) fail(`the question must name the churn verdict, not the error: ${asks[0].opts.title}`);
// an older journal: round 2's first churn call is journaled as an error and has no -retry step. The replay returns that error, the retry runs live and says progress, and the loop goes on
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong', 'revise-plan-*': (n) => validPlan(`PLAN-${n}`) });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
queueChurn('progress');
script.replayJournal = { 'churn-plan-r2': { verdict: 'uncertain', summary: 'churn judge unavailable: exit 1', source: 'error', error: 'HTTP 429 journaled' } };
try { r = await runAsync('change', changePayload(repo, { ownerIntent: INTENT_TEXT })); } finally { script.replayJournal = null; }
same(churnInputs().map((c) => c.input.rounds.length), [2, 3], 'the journaled error is replayed without a call; the retry runs live, then round 3 is judged');
same(asks.map((a) => a.name), ['plan-blockers'], 'an older journal still reaches the one question, at round 3');
// the budget stops a plan loop the judge keeps calling progress
{
  const savedBudget = process.env.CHANGE_REPAIR_BUDGET_MS;
  process.env.CHANGE_REPAIR_BUDGET_MS = '1';
  reset();
  scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
  script.answer = (n) => (n.startsWith('repair-budget') ? 'abort' : n === 'plan-blockers' ? 'stop' : 'approve');
  queueChurn('progress');
  r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
  if (savedBudget === undefined) delete process.env.CHANGE_REPAIR_BUDGET_MS; else process.env.CHANGE_REPAIR_BUDGET_MS = savedBudget;
  same(asks.map((a) => a.name), ['repair-budget-plan-r2', 'plan-blockers'], 'the budget question, then the blockers');
  same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1'], 'no revise past the budget');
}

// a reply with no verdict at all, and a verdict word that is not pass or fail, are unusable replies: the plan round is incomplete, so the run stops with no question
reset();
scripted({ 'plan-check-opus*': 'looks great to me, ship it', 'plan-check-neon*': 'The tests pass and checks pass. VERDICT: NEEDS REVISION' });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'no verdict, and a buried verdict');
same(asks.map((a) => a.name), [], 'an incomplete plan round asks the owner nothing');

// a run with no owner intent is still gated by its reviewers (no agent-check step, no check-in)
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, {});
r = await done(p);
same(r.result.outcome, 'plan-failed', 'reviewers gate a run with no owner intent');
if (stepNames.includes('check-plan') && logRows().some((x) => x.run === p.name && x.stage === 'check-plan')) fail('agent-check ran without an owner intent');

// agent-check itself: a refusal is a plan blocker, not the end of the run. Fakes in each case: the fake check (`setIntentMode`) refuses every call (`refused`), prints `let-through` (a repeat refusal) on every
// call, or refuses the first call and passes the rest (`refused-then-pass`); the reviewers pass unless a case scripts them; the stub churn judge says churn unless a case queues otherwise; the owner answers as the case says.
const REFUSAL = 'agent-check intent refused the plan: it may have dropped part of the Owner Intent';
const gateRows = (name) => logRows().filter((x) => x.run === name && x.stage === 'plan-gate');
const REVIEWED = ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'revise-plan-r1', 'plan-check-opus-r1', 'plan-check-neon-r1'];
const churnSent = () => churnInputs().map((c) => c.input.rounds.map((x) => x.findings));
for (const mode of ['refused', 'let-through']) {
  // 1+2. fake check: `${mode}` on every call; reviewers pass; churn says churn; the owner answers stop
  reset();
  setIntentMode(mode);
  script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
  p = changePayload(repo, { ownerIntent: INTENT_TEXT });
  r = await done(p);
  same(r.result.outcome, 'plan-failed', `${mode}: stop ends the run plan-failed`);
  same(names(r.calls), REVIEWED, `${mode}: the reviewers ran and the planner revised before the owner was asked; no builder`);
  same(asks.map((a) => a.name), ['plan-blockers'], `${mode}: one question`);
  if (!asks[0].opts.title.includes(REFUSAL) || !asks[0].opts.title.includes('1 blocker(s)') || asks[0].opts.title.includes('flagged a possible drop')) fail(`${mode}: the question must carry the refusal once: ${asks[0].opts.title}`);
  same(gateRows(p.name).map((x) => [x.outcome, x.blockers, x.refused, x.refusedEarlier]), [['failed:stop', 1, true, true]], `${mode}: the failed row says a refusal stood at the gate`);
  const finding = 'agent-check: intent refused the plan, it may have dropped part of the Owner Intent';
  same(churnSent(), [[[finding], [finding]]], `${mode}: the churn judge got the refusal as one finding in each round`);
}
// 3. fake check refuses every call; the owner overrides with a reason: the run goes on and the reason is logged
reset();
setIntentMode('refused');
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'the plan keeps the intent; the check is wrong' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a refusal the owner overrides with a reason');
same(gateRows(p.name).map((x) => [x.outcome, x.blockers, x.refused, x.refusedEarlier, x.reason]), [['override', 1, true, true, 'the plan keeps the intent; the check is wrong']], 'the override row names the refusal and the reason');
same(recordOf(r.result).intentOverride, { reason: 'the plan keeps the intent; the check is wrong' }, 'the record carries the override reason');
for (const want of ['owner overrode the intent gate', 'agent-check intent: refused (blocked:']) if (!r.calls.find((c) => c.name === 'implement').opts.brief.includes(want)) fail(`the builder is not told: ${want}`);
same(logRows().filter((x) => x.run === p.name && x.stage === 'check-plan').map((x) => x.outcome), ['blocked'], 'the check-plan row keeps the outcome word blocked');
// 4. no usable reason, or no answer, is not an override
for (const answer of [{ choice: 'override', reason: '  ' }, 'override']) {
  reset();
  setIntentMode('refused');
  script.answer = (n) => (n === 'plan-blockers' ? answer : 'approve');
  script.reason = () => '';
  p = changePayload(repo, { ownerIntent: INTENT_TEXT });
  r = await done(p);
  same(r.result.outcome, 'plan-failed', `a refusal and an override with no reason: ${JSON.stringify(answer)}`);
  same(gateRows(p.name).map((x) => [x.outcome, x.refused]), [['failed:override', true]], 'logged as failed with the refusal standing');
}
// 5. the shared bar: refusal, override, then approve-plan still asks and names the agent-check outcome and the override
reset();
setIntentMode('refused');
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'owner accepts' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'completed', 'a shared-bar run with an overridden refusal');
same(asks.map((a) => a.name), ['plan-blockers', 'approve-plan'], 'the blocker question, then the unchanged approval');
for (const want of ['agent-check intent: blocked', 'blockers: 1 (you overrode them)']) if (!asks[1].opts.title.includes(want)) fail(`approve-plan lacks "${want}": ${asks[1].opts.title}`);
// 6. the fake check refuses the first call and passes the next: the revise clears the refusal, so no question, no stale refusal note, and the gate row says it was cleared
reset();
setIntentMode('refused-then-pass');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a refusal that the revised plan clears');
same(names(r.calls).slice(0, 6), REVIEWED, 'the reviewers ran, then the planner revised');
same(asks.length, 0, 'no question once the revise clears the refusal');
same(logRows().filter((x) => x.run === p.name && /^check-plan/.test(x.stage)).map((x) => [x.stage, x.outcome]), [['check-plan', 'blocked'], ['check-plan-r1', 'passed']], 'both checks are logged');
same(gateRows(p.name).map((x) => [x.outcome, x.refused, x.refusedEarlier]), [['passed-after-revise', false, true]], 'the gate row says the refusal was cleared');
if (!r.calls.find((c) => c.name === 'revise-plan-r1').opts.brief.includes(REFUSAL)) fail('the planner is not told of the refusal');
{
  const b = r.calls.find((c) => c.name === 'implement').opts.brief;
  if (b.includes('agent-check intent: refused (')) fail('the builder brief still says the plan was refused');
  if (!b.includes('agent-check intent: refused an earlier plan')) fail('the builder brief does not say the refusal was cleared');
}
// 7. refusal cleared in round 1, but a reviewer still fails the revised plan and the owner overrides: that override is not an override of a refusal
reset();
setIntentMode('refused-then-pass');
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'reviewer is wrong' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a cleared refusal and a reviewer blocker the owner overrides');
same(gateRows(p.name).map((x) => [x.outcome, x.blockers, x.refused, x.refusedEarlier]), [['override', 1, false, true]], 'the override row does not claim a standing refusal');
if (asks[0].opts.title.includes(REFUSAL)) fail('the question still names the cleared refusal');
// 8. refused, then the revise-round check could not run (error, let through): the builder note must not say the revised plan passed the check
reset();
setIntentMode('refused-then-error');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a refusal, then an agent-check error in the revise round, is let through');
same(logRows().filter((x) => x.run === p.name && /^check-plan/.test(x.stage)).map((x) => [x.stage, x.outcome]), [['check-plan', 'blocked'], ['check-plan-r1', 'error'], ['check-plan-r1-retry', 'error']], 'the refusal, then the error, then its retry');
same(gateRows(p.name).map((x) => [x.outcome, x.refused, x.refusedEarlier]), [['passed-after-revise', false, true]], 'the gate row: refusal not standing, but one happened earlier');
{
  const b = r.calls.find((c) => c.name === 'implement').opts.brief;
  if (b.includes('then passed the check')) fail('the builder brief claims the revised plan passed a check that errored');
  if (!b.includes('then ended as error, not passed')) fail('the builder brief does not say how the revised plan check ended');
  if (!b.includes('the intent check did not run')) fail('the builder is not told the intent check did not run');
}
// 9. error-let-through on a plain run (nothing left over from the cases above)
reset();
setIntentMode('error-let-through');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'agent-check error is let through');
if (!r.calls.find((c) => c.name === 'implement').opts.brief.includes('the intent check did not run')) fail('the builder is not told the intent check did not run');
// (a) shared bar, the check errors on the call and on its retry: the round is blocked, the planner is not asked to revise, the owner is asked and the default answer stops the run
reset();
setIntentMode('error-why');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a check that did not run, at the shared bar, does not pass the round');
same(asks.map((a) => a.name), ['plan-blockers'], 'the owner is asked, and approve-plan is not reached');
if (!asks[0].opts.title.includes('The intent check did not run (ERR-SENTINEL upstream 503). Stop ends this run; start the change again')) fail(`the plan-blockers title does not say so: ${asks[0].opts.title}`);
if (r.calls.some((c) => c.name.startsWith('revise-plan'))) fail('the planner was asked to revise for a check that did not run');
same(logRows().filter((x) => x.run === p.name && /^check-plan/.test(x.stage)).map((x) => [x.stage, x.outcome, String(x.error ?? '').includes('ERR-SENTINEL'), Boolean(x.retry)]), [['check-plan', 'error', true, false], ['check-plan-retry', 'error', true, true]], 'both calls are logged with the cause, and the retry is marked');
same(gateRows(p.name).map((x) => [x.outcome, x.intent_not_run, x.overridden]), [['failed:stop', true, false]], 'the gate row says the check did not run and nothing was overridden');
{
  const top = fs.readFileSync(artifactOf(p.name), 'utf8');
  if (!top.includes('the intent check did not run')) fail('the page does not say the intent check did not run');
  if (top.includes('blockers: none') || top.includes('Ready for your decision')) fail('the page says ready or no blockers beside a check that did not run');
}
// (a2) the same, and the owner overrides with a reason: approve-plan says the check did not run, and the rows say so
reset();
setIntentMode('error-why');
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'the check is down; the owner accepts the plan' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'completed', 'an owner override with a reason goes on to approve-plan');
{
  const approve = asks.find((a) => a.name === 'approve-plan');
  if (!approve || !approve.opts.title.includes('the intent check did not run')) fail(`the approve-plan title does not say so: ${approve && approve.opts.title}`);
  if (approve && approve.opts.title.includes('agent-check intent: error')) fail('the approve-plan title still shows agent-check intent: error');
}
same(gateRows(p.name).map((x) => [x.outcome, x.intent_not_run, x.overridden]), [['override', true, true]], 'the override row carries the check did not run');
same(logRows().filter((x) => x.run === p.name && x.stage === 'plan-approval').map((x) => [x.outcome, x.intent_not_run, x.overridden]), [['approved', true, true]], 'the approval row carries both measures');
// (b) shared bar, the check errors once and passes on its retry: no blocker, approve-plan is reached, exactly two calls, the note says it passed on retry
reset();
setIntentMode('error-then-pass');
script.answer = () => 'approve';
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'completed', 'an error that passes on its retry is no blocker');
same(asks.map((a) => a.name), ['approve-plan'], 'approve-plan is reached with no plan-blockers');
same(intentCalls().filter((l) => l.includes(`--turn-key change:${p.name}:`)).length, 2, 'exactly two calls: the check and its retry');
{
  const b = r.calls.find((c) => c.name === 'implement').opts.brief;
  if (!b.includes('errored once (ERR-SENTINEL upstream 503), passed on retry')) fail('the builder brief does not say the check passed on its retry');
}
same(logRows().filter((x) => x.run === p.name && x.stage === 'plan-approval').map((x) => x.intent_not_run), [false], 'the approval row: the check ran');
// (c) personal bar, the check errors on the call and on its retry: let through, shown on the page, the note and the brief
reset();
setIntentMode('error-why');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'personal' });
r = await done(p);
same(r.result.outcome, 'completed', 'at the personal bar an error that persists is let through');
{
  const top = fs.readFileSync(artifactOf(p.name), 'utf8');
  if (!/^\*\*Ready for your decision \(the intent check did not run\)\*\* · reviewers: .+ · the intent check did not run · bar: .+ = personal$/m.test(top)) fail('the personal page line is not the expected one');
  const b = r.calls.find((c) => c.name === 'implement').opts.brief;
  if (!b.includes('ERR-SENTINEL')) fail('the builder brief does not carry the cause');
}
// (d) replay of an older journal: check-plan has no error field. A journaled pass is replayed with no retry; a journaled error with no error field runs the retry live, once, and reaches the same gate as a fresh run
reset();
setIntentMode('error-why');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
let before = stepNames.length;
script.replayJournal = { 'check-plan': { outcome: 'passed', detail: 'pass', quote: '' } };
try { r = await runAsync('change', p); } finally { script.replayJournal = null; }
dropWorktree(repo, r.result);
if (stepNames.slice(before).includes('check-plan-retry')) fail('an older passed check-plan replayed with a retry');
reset();
setIntentMode('error-why');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
before = stepNames.length;
script.replayJournal = { 'check-plan': { outcome: 'error', detail: 'error-let-through', quote: '' } };
try { r = await runAsync('change', p); } finally { script.replayJournal = null; }
dropWorktree(repo, r.result);
same(stepNames.slice(before).filter((n) => n === 'check-plan-retry').length, 1, 'an older errored check-plan: the retry runs live, once');
same(r.result.outcome, 'plan-failed', 'an older errored check-plan reaches the same blocker gate as a fresh run');
same(gateRows(p.name).map((x) => [x.outcome, x.intent_not_run, x.overridden]), [['failed:stop', true, false]], 'and writes the same gate row');
// the journaled results decode against the schema the code registered (replay rule: a new optional key must not break an older journal)
const cpSchema = stepReturns['check-plan'];
decodeReply(cpSchema, { outcome: 'passed', detail: 'pass' }, 'an older passed check-plan');
decodeReply(cpSchema, { outcome: 'error', detail: 'error-let-through' }, 'an older errored check-plan');
let noOutcome = false;
try { decodeReply(cpSchema, { detail: 'pass' }, 'no outcome'); } catch { noOutcome = true; }
same(noOutcome, true, 'a check-plan result without outcome does not decode');
// each attempt gets its own turn key, so a rerun under the same name never reuses a refuse-once pass
const keys = intentCalls().filter((l) => l.includes('--turn-key change:')).map((l) => l.match(/--turn-key (\S+)/)[1]);
if (new Set(keys).size !== keys.length) fail(`turn keys repeat: ${JSON.stringify(keys)}`);

// A plan refusal that names a requirement (`agent-check intent --kind plan`): the fake check prints the second line `refused requirement 7/18 (0.97) "<text>"`. The index and the quoted text go into the
// `plan-blockers` ask and nowhere else: not workflows.jsonl (ask-owner rows included), not the planner's revise brief, not any other brief, not the readable artifact.
const NAMED = 'requirement 7 of 18 (0.97)';
const quoteNowhereElse = (r, p, what) => {
  if (JSON.stringify(logRows()).includes(NAMED_QUOTE)) fail(`${what}: the quote reached workflows.jsonl`);
  for (const c of r.calls) if (JSON.stringify(c.opts).includes(NAMED_QUOTE)) fail(`${what}: the quote reached the brief of ${c.name}`);
  if (fs.readFileSync(artifactOf(p.name), 'utf8').includes(NAMED_QUOTE)) fail(`${what}: the quote reached the readable artifact`);
};
// (a) named on every call, the owner stops: the ask shows the index and the quote after the static refusal blocker; both checks asked for a plan
reset();
setIntentMode('refused-named');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a named refusal that the owner stops');
{
  const title = asks[0].opts.title;
  if (!title.includes(REFUSAL) || !title.includes('1 blocker(s)')) fail(`the ask lost the refusal blocker: ${title}`);
  if (!title.includes(`agent-check named ${NAMED}: "${NAMED_QUOTE}". Read `)) fail(`the ask does not name the requirement and quote it: ${title}`);
  quoteNowhereElse(r, p, 'a named refusal');
  const mine = intentCalls().filter((l) => l.includes(`--turn-key change:${p.name}:`));
  same(mine.length, 2, 'the plan was checked twice (round 0 and round 1)');
  if (!mine.every((l) => l.includes('--kind plan'))) fail(`change did not pass --kind plan on every check: ${JSON.stringify(mine)}`);
  same(logRows().filter((x) => x.run === p.name && /^check-plan/.test(x.stage)).map((x) => [x.stage, x.outcome]), [['check-plan', 'blocked'], ['check-plan-r1', 'blocked']], 'both checks are logged as blocked');
}
// (b) a refusal with no name (naming failed, or an older check): the ask shows nothing about agent-check's own words
reset();
setIntentMode('refused');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
if (asks[0].opts.title.includes('agent-check named')) fail(`an unnamed refusal is shown as named: ${asks[0].opts.title}`);
// (c) named in round 0, passes in round 1, a reviewer still blocks: the latest check did not refuse, so the ask says nothing of it
reset();
setIntentMode('refused-named-then-pass');
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'reviewer is wrong' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
if (asks[0].opts.title.includes('agent-check named') || asks[0].opts.title.includes(NAMED_QUOTE)) fail(`a cleared refusal is still named in the ask: ${asks[0].opts.title}`);
quoteNowhereElse(r, p, 'a cleared named refusal');
// (d) named in round 0, refused without a name in round 1: the round 0 quote is stale and must not be shown
reset();
setIntentMode('refused-named-then-refused');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
if (!asks[0].opts.title.includes(REFUSAL)) fail('the second refusal is not a blocker');
if (asks[0].opts.title.includes('agent-check named') || asks[0].opts.title.includes(NAMED_QUOTE)) fail(`a stale quote from round 0 is shown: ${asks[0].opts.title}`);
// (e) REPLAY. T3 suspends the run on every reviewer agent and resumes it by replaying the journal: a step that is in it returns its journaled value and its body does not run again.
// The quote must therefore travel in the step's returned value. The run is suspended at the first reviewer of round 1; the second run replays the journal with the fake check now answering `pass`,
// so a check that ran again would clear the refusal. The title must still name the requirement, and the fake check must not be called again by the replayed steps.
reset();
setIntentMode('refused-named');
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
script.suspendAt = (n) => n === 'plan-check-opus-r1';
let first;
try { first = await runUntilSuspended('change', p); } finally { script.suspendAt = null; }
same(first.suspended, true, 'the run suspends at the first reviewer of round 1');
const journal = script.journal;
if (!journal['check-plan-r1'] || journal['check-plan-r1'].quote !== NAMED_QUOTE || journal['check-plan-r1'].detail !== NAMED) fail(`the journaled check does not carry the quote: ${JSON.stringify(journal['check-plan-r1'])}`);
for (const [what, edit, wantQuote] of [['the journal as it is', (j) => j, true], ['a journal from before the quote existed', (j) => { delete j['check-plan-r1'].quote; return j; }, false]]) {
  setIntentMode('pass');
  asks.length = 0;
  const callsBefore = intentCalls().length;
  script.replayJournal = edit(JSON.parse(JSON.stringify(journal)));
  let again;
  try { again = await runAsync('change', p, first.runId); } finally { script.replayJournal = null; }
  dropWorktree(repo, again.result);
  same(intentCalls().length, callsBefore, `${what}: a replayed check does not call agent-check again`);
  same(asks.map((a) => a.name), ['plan-blockers'], `${what}: the replayed run reaches the blocker question`);
  const title = asks[0].opts.title;
  if (!title.includes(`agent-check named ${NAMED}`)) fail(`${what}: the replayed ask lost the index: ${title}`);
  if (title.includes(NAMED_QUOTE) !== wantQuote) fail(`${what}: the replayed ask quote present=${title.includes(NAMED_QUOTE)}, want ${wantQuote}: ${title}`);
  if (JSON.stringify(logRows()).includes(NAMED_QUOTE)) fail(`${what}: the quote reached workflows.jsonl`);
}

// the shared bar: the approve-plan prompt carries the absolute path of the readable plan and the verdicts, and the file holds the plan
reset();
scripted({ 'explore-and-plan': validPlan('PLAN-SHARED-SENTINEL') });
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'completed', 'shared bar');
same(asks.map((a) => a.name), ['approve-plan'], 'one question');
const title = asks[0].opts.title;
if (!path.isAbsolute(artifactOf(p.name)) || !title.includes(artifactOf(p.name))) fail(`the approval does not name the artifact path: ${title}`);
for (const want of ['opus PASS', 'neon PASS', 'blockers: 0']) if (!title.includes(want)) fail(`the approval prompt lacks "${want}": ${title}`);
if (!fs.readFileSync(artifactOf(p.name), 'utf8').includes('PLAN-SHARED-SENTINEL')) fail('the artifact lacks the plan');
// the stage limits: every stage this scenario ran showed its limit (checked on each call), and the stage rows carry it
expectLimitsSeen(['explore', 'planCheck', 'revise', 'implement', 'checkin', 'diffReview'], 'change-gate');
limitRows('explore-and-plan', 900000, 'change-gate');
limitRows('plan-check', 600000, 'change-gate');
limitRows('implement', 1800000, 'change-gate');
limitRows('diff-review', 900000, 'change-gate');
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_PLAN_FILE = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
// The plan lives in the run's plan file (#1581). Here the scenario writes it itself (script.manualPlanFile), so the chat reply and the file can differ.
const INTENT_TEXT = 'OWNER-INTENT-PLAN-FILE-SENTINEL';
const plans = path.join(process.env.HOME, '.claude', 'plans');
const plannerRows = (name) => logRows().filter((x) => x.run === name && x.stage === 'planner-reply');
const briefOf = (r, n) => { const c = r.calls.find((x) => x.name === n); return c ? c.opts.brief : ''; };
const fresh = () => { reset(); script.manualPlanFile = true; };
// A journaled step decodes against the schema the code registered for it (stepReturns), as a replayed journal would be read. No schema registered is a failure, not a pass.
const decodes = (step) => { if (!stepReturns[step]) return false; try { decodeReply(stepReturns[step], script.journal[step], step); return true; } catch { return false; } };
const putPlan = (ctx, text) => fs.writeFileSync(ctx.planFile, text, 'utf8');
const PLAN_V1 = validPlan('PLAN-V1 the first full plan. ' + 'a'.repeat(400));
const FILE_PLAN = validPlan('FILE-PLAN-SENTINEL a full revised plan. ' + 'f'.repeat(400));
const LONG_REPLY = 'LONG-REPLY-SENTINEL ' + 'x'.repeat(5500);

// 1. the revise round leaves the file as it was: one retry under revise-plan-r1-file, then the loud end; no reviewer or builder runs after it
fresh();
scripted({
  'explore-and-plan': (n, o, ctx) => { putPlan(ctx, PLAN_V1); return 'Plan written.'; },
  'plan-check-neon': 'VERDICT: FAIL\nneeds more',
  'revise-plan-r1': 'Revised in chat only.',
  'revise-plan-r1-file': 'Revised in chat only, again.',
});
let p = changePayload(repo, { ownerIntent: INTENT_TEXT });
let r = await done(p);
same(r.result.outcome, 'plan-file-failed', 'unchanged after the retry: the run ends loudly');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1', 'revise-plan-r1-file'], 'exactly one retry');
same(names(r.calls).filter((n) => /^plan-check-.*-r1$/.test(n) || n === 'implement'), [], 'no review or build after the unchanged file');
same(plannerRows(p.name).map((x) => [x.call, x.outcome, x.retry === true]), [['explore', 'plan-file', false], ['revise-r1', 'failed:unchanged', false], ['revise-r1-file', 'failed:unchanged', true]], 'the planner-reply rows');
same(plannerRows(p.name)[2].retry_reason, 'failed:unchanged', 'the retry names why it ran');
same(endRows(p.name), ['plan-file-failed'], 'an end row');
if (!r.result.summary.includes('could not be used as the plan') || r.result.summary.includes('undefined')) fail(`the end summary: ${r.result.summary}`);
if (fs.existsSync(artifactOf(p.name))) fail('an artifact was written from an unrevised plan');

// 1b. the journaled plan-file steps decode against their schemas: the writes, the reads, the unchanged read and its retry. A 5-field read from #1654 decodes too, and a read without replyChars is refused.
for (const step of ['write-plan-file-x', 'read-plan-file-x', 'write-plan-file-r1', 'read-plan-file-r1', 'write-plan-file-r1-file', 'read-plan-file-r1-file']) same(decodes(step), true, `${step}: the journaled return decodes against its schema`);
same(script.journal['read-plan-file-r1'].outcome, 'failed:unchanged', 'the unchanged revise read is journaled as failed:unchanged');
same(script.journal['read-plan-file-r1-file'].outcome, 'failed:unchanged', 'the unchanged retry read is journaled as failed:unchanged');
const oldRead = { outcome: 'plan-file', text: 'PLAN', path: '/x/change-a.md', replyChars: 4, fileChars: 4 };
let oldThrew = false;
try { decodeReply(stepReturns['read-plan-file-x'], oldRead, 'old read'); } catch { oldThrew = true; }
same(oldThrew, false, 'a 5-field read as #1654 wrote it decodes');
const noReplyChars = { ...oldRead };
delete noReplyChars.replyChars;
let guardThrew = false;
try { decodeReply(stepReturns['read-plan-file-x'], noReplyChars, 'bad read'); } catch { guardThrew = true; }
same(guardThrew, true, 'the guard: a read without replyChars is refused');

// 2. the revise turn leaves the file unchanged, empty or missing: the retry puts the plan back and its revised file is the plan
for (const how of ['unchanged', 'empty', 'missing']) {
  fresh();
  scripted({
    'explore-and-plan': (n, o, ctx) => { putPlan(ctx, PLAN_V1); return 'Plan written.'; },
    'plan-check-neon': 'VERDICT: FAIL\nneeds more',
    'revise-plan-r1': (n, o, ctx) => {
      if (how === 'empty') fs.writeFileSync(ctx.planFile, '', 'utf8');
      if (how === 'missing') fs.rmSync(ctx.planFile, { force: true });
      return 'Revised in chat only.';
    },
    'revise-plan-r1-file': (n, o, ctx) => { putPlan(ctx, FILE_PLAN); return 'Revised.'; },
  });
  p = changePayload(repo, { ownerIntent: INTENT_TEXT });
  r = await done(p);
  same(r.result.outcome, 'completed', `${how}: the retry writes the plan and the run completes`);
  same(plannerRows(p.name).map((x) => [x.call, x.outcome, x.retry === true]), [['explore', 'plan-file', false], ['revise-r1', `failed:${how}`, false], ['revise-r1-file', 'plan-file', true]], `${how}: the planner-reply rows`);
  const retryBrief = briefOf(r, 'revise-plan-r1-file');
  if (!retryBrief.includes('does not hold the revised plan') || !retryBrief.includes(PLAN_V1)) fail(`${how}: the retry brief lacks the notice or the plan`);
  if (!briefOf(r, 'implement').includes('FILE-PLAN-SENTINEL')) fail(`${how}: the builder did not get the file plan`);
}

// 3. the explore turn leaves a file that cannot be used: the run ends before agent-check, any reviewer or any publish
const EXPLORE_FAILS = [
  ['missing', 'failed:missing', (ctx) => fs.rmSync(ctx.planFile, { force: true })],
  ['empty', 'failed:empty', (ctx) => fs.writeFileSync(ctx.planFile, '', 'utf8')],
  ['whitespace only', 'failed:empty', (ctx) => fs.writeFileSync(ctx.planFile, '  \n\t\n', 'utf8')],
  ['outside, symlink to a sibling with a shared prefix', 'failed:outside', (ctx) => {
    const o = path.join(process.env.HOME, '.claude', 'plans-other'); fs.mkdirSync(o, { recursive: true }); fs.writeFileSync(path.join(o, 'x.md'), FILE_PLAN);
    fs.rmSync(ctx.planFile, { force: true }); fs.symlinkSync(path.join(o, 'x.md'), ctx.planFile);
  }],
  ['outside, symlink to a subfolder', 'failed:outside', (ctx) => {
    const sub = path.join(plans, 'sub'); fs.mkdirSync(sub, { recursive: true }); fs.writeFileSync(path.join(sub, 'x.md'), FILE_PLAN);
    fs.rmSync(ctx.planFile, { force: true }); fs.symlinkSync(path.join(sub, 'x.md'), ctx.planFile);
  }],
  ['unreadable (a folder where the plan file is)', 'failed:unreadable', (ctx) => { fs.rmSync(ctx.planFile, { force: true }); fs.mkdirSync(ctx.planFile); }],
];
for (const [what, want, spoil] of EXPLORE_FAILS) {
  fresh();
  scripted({ 'explore-and-plan': (n, o, ctx) => { spoil(ctx); return 'Plan written.'; } });
  p = changePayload(repo, { ownerIntent: INTENT_TEXT });
  r = await done(p);
  same(r.result.outcome, 'plan-file-failed', `${what}: the run ends`);
  same(names(r.calls), ['explore-and-plan'], `${what}: no agent-check, reviewer or builder after the file`);
  same(plannerRows(p.name).map((x) => [x.call, x.outcome]), [['explore', want]], `${what}: the planner-reply row`);
  same(endRows(p.name), ['plan-file-failed'], `${what}: an end row`);
  if (fs.existsSync(artifactOf(p.name))) fail(`${what}: an artifact was written`);
  same(decodes('read-plan-file-x'), true, `${what}: the journaled read decodes against its schema`);
}

// 3b. the plan file cannot be prepared before the explore turn (a file is where the plans folder is): the write names its outcome, no planner runs, and there is no planner-reply row because no turn ran
fresh();
fs.rmSync(plans, { recursive: true, force: true });
fs.writeFileSync(plans, 'a file where the plans folder is', 'utf8');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
fs.rmSync(plans, { force: true });
fs.mkdirSync(plans, { recursive: true });
same(r.result.outcome, 'plan-file-failed', 'before explore: the run ends loudly');
same(names(r.calls), [], 'before explore: no planner call');
same(plannerRows(p.name), [], 'before explore: no planner-reply row, as no turn ran');
same(endRows(p.name), ['plan-file-failed'], 'before explore: an end row');
if (!r.result.summary.includes('could not be prepared before the planner turn') || r.result.summary.includes('undefined')) fail(`before explore: the summary: ${r.result.summary}`);
same(decodes('write-plan-file-x'), true, 'before explore: the write return decodes against its schema');
same(script.journal['write-plan-file-x'].outcome, 'failed:unreadable', 'before explore: a file where the folder is cannot be written');

// 3c. the plan file is swapped after the reviewers and before the revise turn: the write refuses a symlink or a folder in its place, so no revise turn runs
const SWAPS = [
  ['a symlink to a sibling file', 'failed:outside', (file) => {
    const o = path.join(process.env.HOME, '.claude', 'plans-other'); fs.mkdirSync(o, { recursive: true }); fs.writeFileSync(path.join(o, 'x.md'), FILE_PLAN);
    fs.rmSync(file, { force: true }); fs.symlinkSync(path.join(o, 'x.md'), file);
  }],
  ['a folder where the plan file is', 'failed:unreadable', (file) => { fs.rmSync(file, { force: true }); fs.mkdirSync(file); }],
];
for (const [what, want, swap] of SWAPS) {
  fresh();
  let planPath = '';
  scripted({
    'explore-and-plan': (n, o, ctx) => { planPath = ctx.planFile; putPlan(ctx, PLAN_V1); return 'Plan written.'; },
    'plan-check-neon': () => { swap(planPath); return 'VERDICT: FAIL\nneeds more'; },
  });
  p = changePayload(repo, { ownerIntent: INTENT_TEXT });
  r = await done(p);
  same(r.result.outcome, 'plan-file-failed', `before revise, ${what}: the run ends loudly`);
  same(names(r.calls).filter((n) => n.startsWith('revise-plan')), [], `before revise, ${what}: the planner is not called to revise`);
  same(plannerRows(p.name).map((x) => [x.call, x.outcome]), [['explore', 'plan-file']], `before revise, ${what}: no planner-reply row for the revise`);
  same(endRows(p.name), ['plan-file-failed'], `before revise, ${what}: an end row`);
  if (!r.result.summary.includes('could not be prepared before the planner turn') || !r.result.summary.includes(want) || r.result.summary.includes('undefined')) fail(`before revise, ${what}: the summary: ${r.result.summary}`);
  same(decodes('write-plan-file-r1'), true, `before revise, ${what}: the write return decodes against its schema`);
  same(script.journal['write-plan-file-r1'].outcome, want, `before revise, ${what}: the write is refused as ${want}`);
  if (what.startsWith('a symlink') && fs.readFileSync(path.join(process.env.HOME, '.claude', 'plans-other', 'x.md'), 'utf8') !== FILE_PLAN) fail('the write followed the symlink out of the plans folder');
}

// 4. a long chat reply does not replace the file's plan, at explore or at revise; the reply is logged by its length
fresh();
scripted({
  'explore-and-plan': (n, o, ctx) => { putPlan(ctx, PLAN_V1); return LONG_REPLY; },
  'plan-check-neon': 'VERDICT: FAIL\nneeds more',
  'revise-plan-r1': (n, o, ctx) => { putPlan(ctx, FILE_PLAN); return LONG_REPLY; },
});
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'long replies: the run completes on the files');
if (!briefOf(r, 'implement').includes('FILE-PLAN-SENTINEL') || briefOf(r, 'implement').includes('LONG-REPLY-SENTINEL')) fail('the long reply became the plan');
same(plannerRows(p.name).map((x) => [x.call, x.outcome, x.reply_chars > 5000]), [['explore', 'plan-file', true], ['revise-r1', 'plan-file', true]], 'long replies are logged, not used');

// 5. the planner's briefs name the plan file in the plans folder, say the reply is ignored, and carry no old rule
for (const n of ['explore-and-plan', 'revise-plan-r1']) {
  const b = briefOf(r, n);
  const m = /^Plan file: (.+)$/m.exec(b);
  if (!m || path.dirname(m[1]) !== plans) fail(`${n}: no Plan file line in the plans folder`);
  if (!b.includes('ignored as plan text')) fail(`${n}: the brief does not say the reply is ignored`);
  if (b.includes('Your final message IS the plan') || b.includes('reply with the full revised plan')) fail(`${n}: the brief still says the reply is the plan`);
}

// 6. replay: the journaled read is not repeated, and a replay does not write the plan file again
reset();
let seenFile = '';
scripted({ 'explore-and-plan': (n, o, ctx) => { seenFile = ctx.planFile; return validPlan('REPLAY-PLAN-SENTINEL ' + 'q'.repeat(300)); } });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
script.suspendAt = (n) => n === 'plan-check-opus';
let first;
try { first = await runUntilSuspended('change', p); } finally { script.suspendAt = null; }
same(first.suspended, true, 'the run suspends at the first reviewer');
const journal = script.journal;
if (!journal['read-plan-file-x'] || !journal['read-plan-file-x'].text.includes('REPLAY-PLAN-SENTINEL')) fail(`the read is not journaled: ${JSON.stringify(journal['read-plan-file-x'])}`);
fs.rmSync(seenFile);
script.replayJournal = JSON.parse(JSON.stringify(journal));
// the planner's turn is journaled by T3: the replay returns its outcome and does not run the planner again
script.agentReplay = JSON.parse(JSON.stringify(script.agentOutcomes));
let again;
try { again = await runAsync('change', p, first.runId); } finally { script.replayJournal = null; script.agentReplay = null; }
dropWorktree(repo, again.result);
same(again.result.outcome, 'completed', 'replay after the plan file is gone');
if (fs.existsSync(seenFile)) fail('the replay wrote the plan file again');
if (!briefOf(again, 'implement').includes('REPLAY-PLAN-SENTINEL')) fail('the replay did not use the journaled plan text');
console.log(JSON.stringify({ ok: true }));
});
"""


# The planner's real reply in run readable-docs-recall-r2b (copied verbatim from /tmp/gard-wave1/plan-note-intent.md): a stop hook's answer that replaced the revised plan (#1581).
R2B_NOTE = r"""The hook flagged the numbers in my last reply, so here is where each one comes from.

- **351 and 470 candidate files:** these are the reviewer's counts under the plan's exclusion rules. I didn't recount them or run `--uncited`. The plan treats them as a rough scale and tells the builder to report the real counts.
- **1,497 words in `SKILL.md`, cap under 1,500:** these come from the earlier plan and the cap in `test_skill_docs.py:40`. I didn't recount them this turn.
- **About 120 words for step 5b:** this is my estimate, not a measurement. The builder will see the real count when the cap test runs.
- **Gap budget, 5,900 of 6,000 words:** the parts are 1,000 (Part 1) + 600 (A3) + 3,900 (A4 and on) + 400 (gap section) = 5,900. This assumes the gap section is carved out of the 6,000-word whole-guide budget, not added to it.

None of this has been tested. No code has been written or run, and the plan still waits for approval."""


CHANGE_PLAN_FILE_R2B = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'OWNER-INTENT-R2B-SENTINEL';
const plannerRows = (name) => logRows().filter((x) => x.run === name && x.stage === 'planner-reply');
const INITIAL_PLAN = validPlan('INITIAL-PLAN-SENTINEL a full first plan. ' + 'i'.repeat(1800));
const REVISED_FILE_PLAN = validPlan('REVISED-FILE-PLAN-SENTINEL a full revised plan, every section. ' + 'v'.repeat(1800));
const R2B_NOTE = """ + json.dumps(R2B_NOTE) + r""";
let seenExplorePlanFile = '';
let seenRevisePlanFile = '';
script.manualPlanFile = true;
// The planner writes the plan to its plan file and answers in chat. Before #1581 there is no plan file: the plan is the reply.
scripted({
  'explore-and-plan': (n, o, ctx) => {
    seenExplorePlanFile = ctx.planFile;
    if (!ctx.planFile) return INITIAL_PLAN;
    fs.writeFileSync(ctx.planFile, INITIAL_PLAN, 'utf8');
    return 'Wrote initial plan to file.';
  },
  'plan-check-neon': 'VERDICT: FAIL\nneeds more',
  'revise-plan-r1': (n, o, ctx) => {
    seenRevisePlanFile = ctx.planFile;
    if (ctx.planFile) fs.writeFileSync(ctx.planFile, REVISED_FILE_PLAN, 'utf8');
    return R2B_NOTE;
  },
});
const p = changePayload(repo, { ownerIntent: INTENT_TEXT });
const r = await done(p);
const briefOf = (n) => { const c = r.calls.find((x) => x.name === n); return c ? c.opts.brief : ''; };
for (const rev of ['plan-check-opus-r1', 'plan-check-neon-r1']) {
  const b = briefOf(rev);
  if (!b.includes('REVISED-FILE-PLAN-SENTINEL') || b.includes('The hook flagged the numbers in my last reply')) fail(`${rev}: reviewers see the r2b note instead of REVISED-FILE-PLAN-SENTINEL`);
}
same(Boolean(seenExplorePlanFile && seenRevisePlanFile), true, 'both planner turns were given a plan file');
same(r.result.outcome, 'completed', 'the run completes on the plan in the file');
same(intentCaptured('delivered').includes('REVISED-FILE-PLAN-SENTINEL'), true, 'agent-check got the file plan');
same(intentCaptured('delivered').includes('The hook flagged'), false, 'agent-check never got the note');
if (!briefOf('implement').includes('REVISED-FILE-PLAN-SENTINEL') || briefOf('implement').includes('The hook flagged')) fail('the builder did not get the file plan');
const art = fs.readFileSync(artifactOf(p.name), 'utf8');
if (!art.includes('REVISED-FILE-PLAN-SENTINEL') || art.includes('The hook flagged')) fail('the readable artifact does not show the file plan');
if (names(r.calls).includes('revise-plan-r1-file')) fail('the file retry ran although the plan file was written');
const rows = plannerRows(p.name);
same(rows.map((x) => [x.outcome, x.call]), [['plan-file', 'explore'], ['plan-file', 'revise-r1']], 'a planner-reply row per planner call');
same(rows[1].reply_chars, R2B_NOTE.trim().length, 'the note is logged by length and not used');
if (!rows.every((x) => x.run_id && x.path && x.file_bytes > 0)) fail('the planner-reply rows lack run_id, path or file_bytes');
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_OWNER_REVISE = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'OWNER-INTENT-REVISE-SENTINEL';
const REASON = 'OWNER-REASON-SENTINEL make step 2 smaller';
const ownerAnswers = (...seq) => { const left = [...seq]; script.answer = (n) => (n.startsWith('approve-plan') ? left.shift() ?? 'approve' : n.startsWith('plan-blockers') ? 'stop' : 'approve'); };
const brief = (r, n) => r.calls.find((c) => c.name === n).opts.brief;
const gateRows = (name) => logRows().filter((x) => x.run === name && x.stage === 'plan-gate');
const approvalRows = (name) => logRows().filter((x) => x.run === name && x.stage === 'plan-approval');
// a publisher that gives each artifact its own id, so the final comment gate can be seen to hold both
const counter = path.join(tmpRoot, 'pub-counter');
fs.writeFileSync(counter, '0');
process.env.CHANGE_SHARTIFACT_BIN = fakeBin('sp-count', `c=$(cat '${counter}'); c=$((c+1)); echo $c > '${counter}'; echo "rev$c"; echo "https://shartifacts.example.com/view/rev$c"`);
const FIRST = { choice: 'revise', reason: REASON };

// 8. revise, then approve: the owner's reason goes to the planner and the same gate runs again; no run ends
reset();
scripted({ 'explore-and-plan': validPlan('PLAN-V1'), 'revise-plan-r1': validPlan('PLAN-V2-OWNER') });
script.answer = (n) => (n === 'approve-plan' ? FIRST : 'approve');
let p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
let r = await done(p);
same(r.result.outcome, 'completed', 'revise then approve');
same(names(r.calls).slice(0, 7), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'revise-plan-r1', 'plan-check-opus-r1', 'plan-check-neon-r1', 'implement'], 'the owner round: one revise, the same reviewers, then the build');
same(asks.map((a) => a.name).filter((n) => !n.startsWith('repair')), ['approve-plan', 'approve-plan-o1'], 'asked again after the revise');
same(asks[0].opts.choices.map((c) => [c.value, Boolean(c.requireReason)]), [['approve', false], ['revise', true], ['stop', false]], 'approve, revise (reason needed), stop');
{
  const b = brief(r, 'revise-plan-r1');
  if (!b.startsWith('Seat: Planner') || !b.includes('The owner read your plan and asked for changes.')) fail('the revise brief does not open as an owner round');
  if (b.includes('judged against the Owner Intent and did not pass')) fail('an owner round brief carries the reviewer-fail opening line');
  const sec = b.slice(b.indexOf('## Owner asked for changes'));
  if (!b.includes('## Owner asked for changes\n' + REASON) || b.indexOf('## Owner asked for changes') > b.indexOf('## Current plan') || !sec.includes('## Reviewer findings (from the last review round, for context)')) fail(`the owner section is missing or misplaced: ${b}`);
  if (!/^Plan file: /m.test(b) || b.includes('Your final message IS the plan') || b.includes('reply with the full revised plan')) fail('the owner round brief does not name the plan file, or still says the reply is the plan');
  if (!b.includes(INTENT_TEXT)) fail('the Owner Intent is not in the owner round brief');
}
if (!brief(r, 'implement').includes('PLAN-V2-OWNER') || brief(r, 'implement').includes('PLAN-V1')) fail('the builder must get the plan the owner asked for');
same(churnInputs().length, 0, 'the churn judge is not asked about the owner round');
const art0 = fs.readFileSync(artifactOf(p.name), 'utf8');
const art1 = fs.readFileSync(artifactOf(p.name).replace('-intent.md', '-intent-o1.md'), 'utf8');
if (!art0.includes('PLAN-V1') || art0.includes('PLAN-V2-OWNER') || !art1.includes('PLAN-V2-OWNER') || !art1.includes(`Owner round 0 asked: ${REASON}`)) fail('the second artifact is not the revised plan with the owner round in its history');
same(approvalRows(p.name).map((x) => [x.outcome, x.round, x.reason, x.owner_rounds]), [['revise', 0, REASON, undefined], ['approved', undefined, undefined, 1]], 'plan-approval rows: the revise, then the approval');
same(gateRows(p.name).map((x) => [x.outcome, x.owner_round]), [['passed', 0], ['passed-after-revise', 1]], 'plan-gate rows carry the owner round');
{
  const checks = csCalls().filter((c) => c.startsWith('check '));
  for (const id of ['rev1', 'rev2']) if (!checks.includes(`check --shartifact ${id}`)) fail(`the final comment gate does not hold ${id}: ${JSON.stringify(checks)}`);
}
same(recordOf(r.result).intentShartifactId, 'rev2', 'the record names the last intent review');

// 9. a reviewer fails the owner's revised plan: one auto-revise first, then the judge sees only the rounds since the owner's revise
reset();
scripted({ 'explore-and-plan': validPlan('PLAN-V1'), 'revise-plan-r1': validPlan('PLAN-V2-OWNER'), 'revise-plan-r2': validPlan('PLAN-V3-AUTO'), 'plan-check-neon-r*': 'VERDICT: FAIL\nstill wrong' });
ownerAnswers(FIRST);
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'the owner round still fails a reviewer and the owner stops');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1', 'revise-plan-r2'], 'one auto-revise after the owner round, then the judge');
same(churnInputs().map((c) => c.input.rounds.map((x) => x.round)), [[1, 2]], 'the judge sees the owner round and the auto round, not the plan before the owner');
same(asks.map((a) => a.name), ['approve-plan', 'plan-blockers-o1'], 'the blocker question of owner round 1');
same(asks[1].opts.choices.map((c) => [c.value, Boolean(c.requireReason)]), [['override', true], ['stop', false]], 'override still needs a reason');
same(gateRows(p.name).map((x) => [x.outcome, x.owner_round]), [['passed', 0], ['failed:stop', 1]], 'a gate row per owner round; the last one is the run\'s');
if (brief(r, 'revise-plan-r2').includes('The owner read your plan')) fail('the auto round is briefed as an owner round');

// 10. the notes the plan loop wrote survive an owner revise; the post-loop notes are written again. At the shared bar the check that did not run is a blocker, so the owner overrides it (with a reason) at each plan-blockers ask, then revises.
reset();
setIntentMode('refused-then-error');
scripted({ 'explore-and-plan': validPlan('PLAN-V1') });
ownerAnswers(FIRST);
{
  const answerNow = script.answer;
  script.answer = (n) => (n.startsWith('plan-blockers') ? { choice: 'override', reason: 'the check is down; the owner accepts the plan' } : answerNow(n));
}
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'completed', 'a refusal, an agent-check error, then an owner revise (shared bar: the error is overridden at plan-blockers)');
{
  const b = brief(r, 'implement');
  if (!b.includes('agent-check intent: error (exit 1): the intent check did not run')) fail('a note from the last plan round was lost at the owner revise');
  if (b.includes(artifactOf(p.name) + ' ') || b.includes(artifactOf(p.name) + '\n') || !b.includes('-intent-o1.md')) fail('the notes name the first artifact, or not the last');
}

// 11. revise then stop; revise with no reason
reset();
ownerAnswers(FIRST, 'stop');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'rejected:stop', 'revise, then stop');
if (r.calls.some((c) => c.name === 'implement')) fail('the builder started after a stop');
same(approvalRows(p.name).map((x) => x.outcome), ['revise', 'rejected:stop'], 'both owner answers are logged');
reset();
script.answer = (n) => (n === 'approve-plan' ? { choice: 'revise', reason: '  ' } : 'approve');
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' }));
same(r.result.outcome, 'rejected:revise-no-reason', 'revise with no reason');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), [], 'nothing was sent to the planner');

// 12. the personal bar asks no approval and never loops
reset();
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same([r.result.outcome, asks.length], ['completed', 0], 'personal bar');

// 13. the owner's revise (#1581): the planner does not edit the plan file, so the retry under revise-plan-r1-file carries the owner's reason before the current plan, and its file is the plan
reset();
script.manualPlanFile = true;
const OWNER_PLAN_V1 = validPlan('OWNER-PLAN-V1 the first full plan. ' + 'o'.repeat(400));
const OWNER_FILE_PLAN = validPlan('OWNER-FILE-PLAN-SENTINEL the revised plan the owner asked for. ' + 'w'.repeat(400));
scripted({
  'explore-and-plan': (n, o, ctx) => { fs.writeFileSync(ctx.planFile, OWNER_PLAN_V1, 'utf8'); return 'Plan written.'; },
  'revise-plan-r1': 'Revised in chat only.',
  'revise-plan-r1-file': (n, o, ctx) => { fs.writeFileSync(ctx.planFile, OWNER_FILE_PLAN, 'utf8'); return 'Revised.'; },
});
script.answer = (n) => (n === 'approve-plan' ? FIRST : 'approve');
const p13 = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p13);
same(r.result.outcome, 'completed', 'owner revise, file unchanged: the retry writes the plan and the run completes');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1', 'revise-plan-r1-file'], 'owner revise: exactly one retry');
{
  const b = brief(r, 'revise-plan-r1-file');
  const at = b.indexOf('## Owner asked for changes');
  if (!b.includes('The owner read your plan and asked for changes.') || !b.includes('## Owner asked for changes\n' + REASON) || at < 0 || at > b.indexOf('## Current plan')) fail(`the owner section is missing or misplaced in the retry: ${b}`);
  if (!b.includes('does not hold the revised plan')) fail('the owner retry brief lacks the notice that the file was not revised');
}
if (!brief(r, 'implement').includes('OWNER-FILE-PLAN-SENTINEL') || brief(r, 'implement').includes('Revised in chat only')) fail('the builder must get the revised file plan');
same(logRows().filter((x) => x.run === p13.name && x.stage === 'planner-reply').map((x) => [x.call, x.outcome, x.retry === true]), [['explore', 'plan-file', false], ['revise-r1', 'failed:unchanged', false], ['revise-r1-file', 'plan-file', true]], 'owner revise: the planner-reply rows');
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_LOCKS = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const intentFile = path.join(tmpRoot, 'owner.md');
const TEXT = 'VOUCHED-INTENT-TEXT\n';
fs.writeFileSync(intentFile, TEXT);
const base = (extra = {}) => changePayload(repo, { ownerIntentFile: intentFile, ...extra });
const noAgents = (r, what) => { if (r.calls.length !== 0) fail(`${what}: an agent started: ${names(r.calls)}`); };

// vouched: the file's text is the owner intent every agent sees, checked three times (start, after approval, before the record), and the record names the file and its digest
reset();
let before = vouchCalls().length;
let p = base();
let r = await done(p);
same(r.result.outcome, 'completed', 'a vouched intent file');
for (const c of r.calls) if (!c.opts.brief.includes('VOUCHED-INTENT-TEXT')) fail(`${c.name} did not get the file's text as the owner intent`);
for (const c of r.calls.filter((x) => /^(plan-check-|checkin-|diff-review-)/.test(x.name))) if (!c.opts.brief.includes(`Owner Intent (immutable, vouched at sign-off, sha256 ${sha256(TEXT)})`)) fail(`${c.name} does not carry the vouched label and digest`);
same(vouchCalls().slice(before), [`verify ${intentFile}`, `verify ${intentFile}`, `verify ${intentFile}`], 'vouch verify ran at the start, after approval and before the record');
let rec = recordOf(r.result);
same([rec.intentFile, rec.intentSha], [intentFile, sha256(TEXT)], 'the record holds the file and its digest');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts the record change wrote');
// the same text in the payload is fine; different text is plan-mismatch
reset();
same((await done(base({ ownerIntent: TEXT.trim() }))).result.outcome, 'completed', 'ownerIntent equal to the file');
r = await done(base({ ownerIntent: 'something else' }));
same(r.result.outcome, 'plan-mismatch', 'ownerIntent that differs from the file');
noAgents(r, 'plan-mismatch');

// fail closed: a missing file, not vouched, vouched only at a lower level
for (const [what, apply, expect] of [
  ['a missing file', () => {}, 'vouch-failed'], ['vouch verify fails', () => setVouch('fail'), 'vouch-failed'],
  ['a lowered pass', () => setVouch('lowered'), 'vouch-failed'], ['a pass at a lighter level', () => setVouch('answer'), 'vouch-failed'],
]) {
  reset(); apply();
  p = what === 'a missing file' ? changePayload(repo, { ownerIntentFile: path.join(tmpRoot, 'nope.md') }) : base();
  r = await done(p);
  same(r.result.outcome, expect, what);
  noAgents(r, what);
  if (!endRows(p.name).includes('vouch-failed')) fail(`${what}: no end row`);
}
// edited while the owner's approval is open (shared bar): caught before the build
reset();
script.answer = (n) => { if (n === 'approve-plan') fs.writeFileSync(intentFile, 'EDITED WHILE APPROVING\n'); return 'approve'; };
r = await done(base({ bar: 'shared' }));
same(r.result.outcome, 'vouch-failed', 'an intent file edited during approval');
if (r.calls.some((c) => c.name === 'implement')) fail('the builder started on an edited intent file');
fs.writeFileSync(intentFile, TEXT);
// no longer vouched after the approval
reset();
script.answer = (n) => { if (n === 'approve-plan') setVouch('fail'); return 'approve'; };
r = await done(base({ bar: 'shared' }));
same([r.result.outcome, r.calls.some((c) => c.name === 'implement')], ['vouch-failed', false], 'vouch withdrawn during approval');
// edited during the build: no record is written
reset();
scripted({ implement: () => { fs.writeFileSync(intentFile, 'EDITED WHILE BUILDING\n'); return 'built'; } });
p = base();
r = await done(p);
same(r.result.outcome, 'vouch-failed', 'an intent file edited during the build');
if (fs.existsSync(recordFileFor(p.name))) fail('a change record was written for an edited intent file');
fs.writeFileSync(intentFile, TEXT);

// comment-sync: unread owner comments stop the run before it starts; a failed read, bad arguments or a missing binary also stop it
reset(); fs.writeFileSync(csCallsFile, '');
setCs('unread');
r = await done(changePayload(repo, { commentSync: { pr: 'o/r#5' } }));
same(r.result.outcome, 'comments-unread', 'unread owner comments');
noAgents(r, 'comments-unread');
if (!r.result.summary.includes('unread comment')) fail(`the summary does not list the comments: ${r.result.summary}`);
same(csCalls(), ['check --pr o/r#5'], 'comment-sync check was run on the PR');
for (const mode of ['bad', 'unreadable']) { setCs(mode); r = await done(changePayload(repo, { commentSync: { shartifact: 'abc123' } })); same(r.result.outcome, 'comment-sync-failed', `comment-sync ${mode}`); noAgents(r, mode); }
setCs('clean');
process.env.CHANGE_COMMENT_SYNC_BIN = '/nonexistent/comment-sync';
r = await done(changePayload(repo, { commentSync: { pr: 'o/r#5' } }));
same(r.result.outcome, 'comment-sync-failed', 'a missing comment-sync binary');
process.env.CHANGE_COMMENT_SYNC_BIN = csBin;
// clean: every target is checked at the start and again before the record
fs.writeFileSync(csCallsFile, '');
r = await done(changePayload(repo, { commentSync: { pr: 'o/r#5', shartifact: 'abc123' } }));
same(r.result.outcome, 'completed', 'no unread comments');
const one = ['check --pr o/r#5', 'check --shartifact abc123'];
same(csCalls(), [...one, ...one], 'every target checked at the start and before the record');
// a comment that arrives during the run stops it before the record is written
reset();
scripted({ implement: () => { setCs('unread'); return 'built'; } });
p = changePayload(repo, { commentSync: { pr: 'o/r#5' } });
r = await done(p);
same(r.result.outcome, 'comments-unread', 'a comment that arrived during the run');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written with unread comments');
// no targets, no calls
reset(); fs.writeFileSync(csCallsFile, '');
await done(changePayload(repo, {}));
same(csCalls(), [], 'comment-sync is not called without a target');
// a payload that still names a Plane Page fails closed: nothing runs, no agent starts
reset(); fs.writeFileSync(csCallsFile, '');
p = changePayload(repo, { commentSync: { pr: 'o/r#5', planePage: 'proj:page1' } });
r = await done(p);
same(r.result.outcome, 'bad-payload', 'a retired planePage target');
noAgents(r, 'bad-payload');
same(csCalls(), [], 'comment-sync is not called for a payload that is refused');
if (!r.result.summary.includes('retired')) fail(`the summary says why: ${r.result.summary}`);
if (!endRows(p.name).includes('bad-payload')) fail('the refusal is not logged');
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_LOOP = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'LOOP-OWNER-INTENT-SENTINEL';
const GAPS = 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.ts:1';
const baseHead = gitIn(repo, 'rev-parse', 'HEAD').trim();

// a clean run: the check-in sits between implement and the diff review, is done by the reviewers on fresh threads, and the record ties it all to the head
reset();
scripted({ implement: writes('a.txt', 'a\n', false) });
let p = changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: 'echo PROOF-SENTINEL' });
let r = await done(p);
same(r.result.outcome, 'completed', 'a clean run');
same(names(r.calls), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'implement', 'checkin-c1-opus', 'checkin-c1-neon', 'diff-review-opus', 'diff-review-neon'], 'agent order');
for (const rv of seatModels.reviewers) {
  const c = r.calls.find((x) => x.name === `checkin-c1-${rv.name}`);
  same(c.opts.model, modelOf(rv), `${rv.name} check-in runs on its reviewer model`);
  if (c.opts.thread || c.opts.brief.includes('Seat: Builder')) fail('the check-in must be a fresh reader, not the builder');
  for (const want of [INTENT_TEXT, 'PROOF-SENTINEL', 'a.txt', 'structured result', 'verdict` (pass or gaps)']) if (!c.opts.brief.includes(want)) fail(`the ${rv.name} check-in brief lacks "${want}"`);
  if (/[$\/]auditing-obligations/.test(c.opts.brief) || /(^|\s)[$]\w/.test(c.opts.brief)) fail(`the ${rv.name} check-in brief carries a skill trigger`);
}
let rec = recordOf(r.result);
same(rec.head, gitIn(r.result.worktreePath ? path.dirname(r.result.worktreePath) === '' ? repo : repo : repo, 'rev-parse', r.result.branch).trim(), 'the record head is the run branch head');
same(rec.baseSha, baseHead, 'the record holds the base commit');
if (rec.head === baseHead) fail('the builder\'s uncommitted work was not committed');
same([rec.checkin.state, rec.checkin.head, rec.fixRounds], ['passed', rec.head, 0], 'check-in state');
same(rec.reviews.map((x) => [x.name, x.verdict]), [['opus', 'pass'], ['neon', 'pass']], 'reviews in the record');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts the record');
if (!logRows().some((x) => x.run === p.name && x.stage === 'checkin' && x.outcome === 'passed')) fail('the check-in is not logged');

// a check-in that says PASS with no rows has checked nothing: an unusable reply, so the round is incomplete and the run ends checkin-failed with no fix and no question
reset();
scripted({ implement: writes('a.txt'), 'checkin-c1-opus': 'VERDICT: PASS', 'fix-gaps-f1': writes('z.txt') });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'checkin-failed', 'a rowless check-in pass is an incomplete round');
if (names(r.calls).includes('fix-gaps-f1')) fail('a check-in PASS with no rows was sent to a builder');
same(asks.map((a) => a.name), [], 'an incomplete check-in asks the owner nothing');

// gaps then a fix, then a failed review and a second fix: the P0 case. Names never collide (the journal rejects a repeat) and the check-in runs again on every new head.
// The first round of a loop fixes without asking anyone and without the churn judge.
reset();
scripted({
  implement: writes('a.txt'), 'checkin-c1-*': GAPS, 'fix-gaps-f1': writes('b.txt'),
  'diff-review-neon-f1': 'VERDICT: FAIL\nneeds more', 'fix-review-f2': writes('c.txt'),
});
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a check-in fix, then a review fix');
if (!r.calls.find((c) => c.name === 'fix-gaps-f1').opts.brief.includes(`agent-report '${p.name}' 'fix-gaps-f1' builder "one line"`)) fail('a fix round brief carries the report line with the run name and the fix stage');
same(names(r.calls), [
  'explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'implement',
  'checkin-c1-opus', 'checkin-c1-neon', 'fix-gaps-f1',
  'checkin-c2-opus', 'checkin-c2-neon', 'diff-review-opus-f1', 'diff-review-neon-f1', 'fix-review-f2',
  'checkin-c3-opus', 'checkin-c3-neon', 'diff-review-opus-f2', 'diff-review-neon-f2',
], 'agent order with two fix rounds');
same(asks.map((a) => a.name), [], 'no question: the first gaps round and the first review round fix at once');
same(churnInputs().length, 0, 'the churn judge is not called on the first round of a loop');
rec = recordOf(r.result);
same([rec.fixRounds, rec.checkin.state, rec.checkin.head === rec.head], [2, 'passed', true], 'the record after two fix rounds');
for (const c of r.calls.filter((x) => x.name.startsWith('fix-'))) {
  same(c.opts.model, modelOf(seatModels.builder), `${c.name} is a builder`);
  same([c.opts.workspace.type, c.opts.workspace.worktreePath], ['existing_worktree', r.result.worktreePath], `${c.name} works in the run's worktree`);
}
if (!r.calls.find((c) => c.name === 'fix-gaps-f1').opts.brief.includes('dropped | a.ts:1')) fail('the fix brief lacks the gap rows');

// AGENT-38: every builder brief (implement, slice, fix-gaps, fix-review) carries the proof paragraph, built from the run's own name and pinned base
const slowSuitesWants = (runName) => ['Proof belongs to the host.', 'Your turn is cut off at 30 minutes', 'Run `date` at the start of your turn', 'About 25 minutes',
  'Edit and commit only inside your worktree', 'Do not select or run tests or suites.', 'Do not write a proof receipt.',
  'The workflow runs the approved command on the exact committed tree and records the receipt.', `Report any blocker for ${runName} with the report line above`, 'Do not claim that verification succeeded', '...HEAD'];
for (const n of ['implement', 'fix-gaps-f1', 'fix-review-f2']) {
  const b = r.calls.find((c) => c.name === n).opts.brief;
  for (const want of slowSuitesWants(p.name)) if (!b.includes(want)) fail(`the ${n} brief lacks "${want}"`);
  if (/Pick the suites|test-changed|suite-receipt|run-and-wake/.test(b)) fail(`the ${n} brief selects or runs a suite: the host proves the tree`);
  if (b.includes('origin/main')) fail(`the ${n} brief names origin/main: the base is the run's pinned commit`);
  if (!new RegExp('git diff --name-only [0-9a-f]{40}\\.\\.\\.HEAD').test(b)) fail(`the ${n} brief does not diff against the pinned base commit`);
}

// the old cap of two fix rounds is gone: while the judge says progress the review loop goes on; the first non-progress verdict asks the owner, and an abort ends it
const fixWrites = (name, opts, ctx) => writes(`${name}.txt`)(name, opts, ctx);
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL\nstill wrong', 'fix-review-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
queueChurn('progress', 'progress');
p = changePayload(repo, {});
r = await done(p);
same(r.result.outcome, 'review-failed', 'a review that keeps failing ends when the judge sees churn and the owner stops it');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1', 'fix-review-f2', 'fix-review-f3'], 'three fix rounds: no cap of two');
same(names(r.calls).filter((n) => n.startsWith('diff-review-neon')), ['diff-review-neon', 'diff-review-neon-f1', 'diff-review-neon-f2', 'diff-review-neon-f3'], 'a review per round');
same(asks.map((a) => a.name), ['repair-stop-review-r4'], 'one question, at the first round the judge calls churn');
same(asks[0].opts.choices.map((c) => c.value), ['continue', 'abort'], 'the review stop offers continue or abort');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.length]), [['review', 2], ['review', 3], ['review', 4]], 'the judge sees every review round so far, from the second round on');
if (!churnInputs()[2].input.rounds[3].diff.includes('fix-review-f3.txt')) fail('the judge was not shown what the last fix changed');
if (!churnInputs()[0].input.rounds[0].findings.some((f) => f.includes('neon: still wrong'))) fail('the judge was not shown the findings');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written for a failed review');
if (!endRows(p.name).includes('review-failed')) fail('no end row');
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-round').map((x) => [x.kind, x.round, x.outcome]), [['review', 2, 'progress'], ['review', 3, 'progress'], ['review', 4, 'churn']], 'every judge verdict is logged');
if (!logRows().some((x) => x.run === p.name && x.stage === 'repair-stop' && x.kind === 'review' && x.choice === 'abort')) fail('the stop and the owner\'s choice are not logged');
// continue: one more fix round, then the judge looks again; no answer ends it
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL\nneeds more', 'fix-review-*': fixWrites });
script.answer = (n) => (n === 'repair-stop-review-r2' ? 'continue' : n.startsWith('repair-stop') ? 'timeout' : 'approve');
r = await done(changePayload(repo, {}));
same(r.result.outcome, 'review-failed', 'continue, then churn again, then no answer');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1', 'fix-review-f2'], 'continue buys exactly one more fix');
same(asks.map((a) => a.name), ['repair-stop-review-r2', 'repair-stop-review-r3'], 'the judge is asked again after the extra round');
// the owner's thinking time is not repair time: the budget clock is marked again when they say continue
if (!stepNames.includes('mark-repair-start-review-stop-r2')) fail('the repair clock did not restart after the owner chose continue');
// a judge that cannot run, or says it cannot tell, is a stop and never a silent continue. A judge that cannot run is called twice (the retry), so it is queued twice.
for (const verdict of ['uncertain', 'error', 'garbage']) {
  reset();
  scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL\nneeds more', 'fix-review-*': fixWrites });
  script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
  queueChurn(...(verdict === 'uncertain' ? [verdict] : [verdict, verdict]));
  r = await done(changePayload(repo, {}));
  same(r.result.outcome, 'review-failed', `judge ${verdict}`);
  same(asks.map((a) => a.name), ['repair-stop-review-r2'], `judge ${verdict} asks the owner`);
  same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1'], `judge ${verdict} does not go on`);
  const title = asks[0].opts.title;
  if (verdict === 'uncertain') {
    if (!title.includes('the churn judge says uncertain: stub uncertain')) fail(`judge uncertain: the question says the verdict: ${title}`);
  } else {
    if (!title.includes('the churn judge did not run: ')) fail(`judge ${verdict}: the question must say the judge did not run: ${title}`);
    if (title.includes('churn judge says')) fail(`judge ${verdict}: a judge that did not run must not read as a verdict: ${title}`);
    if (verdict === 'error' && !title.includes('the churn judge did not run: HTTP 429 stub rate limit')) fail(`judge error: the question must carry the stderr cause: ${title}`);
  }
}
// a review judge that errors once and then answers: the retry answers, the fix round runs, and no question is asked at that round
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL\nneeds more', 'fix-review-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
queueChurn('error', 'progress');
r = await done(changePayload(repo, {}));
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1', 'fix-review-f2'], 'the fix round after the retry runs');
same(asks.map((a) => a.name), ['repair-stop-review-r3'], 'the only question is at round 3, where the judge says churn');
// the time budget is the backstop for a judge that never says churn: past it the owner is asked, and an abort stops the loop
{
  const savedBudget = process.env.CHANGE_REPAIR_BUDGET_MS;
  process.env.CHANGE_REPAIR_BUDGET_MS = '1';
  reset();
  scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL\nneeds more', 'fix-review-*': fixWrites });
  script.answer = (n) => (n.startsWith('repair-budget') ? 'abort' : 'approve');
  queueChurn('progress');
  r = await done(changePayload(repo, {}));
  if (savedBudget === undefined) delete process.env.CHANGE_REPAIR_BUDGET_MS; else process.env.CHANGE_REPAIR_BUDGET_MS = savedBudget;
  same(r.result.outcome, 'review-failed', 'a loop past its budget stops when the owner says so');
  same(asks.map((a) => a.name), ['repair-budget-review-f1'], 'the budget question');
  same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1'], 'no fix after the budget stop');
}
// a gaps loop and a review loop keep their own rounds: the review judge never sees gaps rounds, and the first failing review is round 1 even after a gaps fix
reset();
scripted({ implement: writes('a.txt'), 'checkin-c1-*': GAPS, 'fix-gaps-*': fixWrites, 'diff-review-neon*': 'VERDICT: FAIL\nneeds more', 'fix-review-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same(r.result.outcome, 'review-failed', 'a check-in fix, then reviews that keep failing');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-gaps-f1', 'fix-review-f2'], 'the review loop starts at its own round 1');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.length]), [['review', 2]], 'the review judge holds review rounds only');
same(asks.map((a) => a.name), ['repair-stop-review-r2'], 'one review stop');

// a gaps loop that keeps finding gaps: round 1 fixes, round 2 goes to the judge, and a stop offers continue, sign-off (with a reason) or abort
reset();
scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-gaps-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop-gaps') ? { choice: 'sign-off', reason: 'owner accepts the gaps' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'signed off at the stop');
same(asks.map((a) => a.name), ['repair-stop-gaps-r2'], 'the gap question, at the second gaps round');
same(asks[0].opts.choices.map((c) => c.value), ['continue', 'sign-off', 'abort'], 'a gaps stop offers continue, sign-off and abort');
same(asks[0].opts.choices[1].requireReason, true, 'a sign-off needs a reason');
same(churnInputs().map((c) => c.input.kind), ['gaps'], 'the gaps judge ran once');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-gaps-f1'], 'one gaps fix before the stop');

// a gaps judge that cannot run, twice (a soft failure: exit 0, source error): the question says the judge did not run and carries the cause, the owner's choices are unchanged, and the stage log holds the cause
reset();
scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-gaps-*': fixWrites });
queueChurn('softerror', 'softerror');
script.answer = (n) => (n.startsWith('repair-stop-gaps') ? 'abort' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(asks.map((a) => a.name), ['repair-stop-gaps-r2'], 'the gaps question, at the second gaps round');
same(asks[0].opts.choices.map((c) => c.value), ['continue', 'sign-off', 'abort'], 'a gaps stop that the judge did not run keeps continue, sign-off and abort');
if (!asks[0].opts.title.includes('and the churn judge did not run: classifier-error: HTTP 429 stub')) fail(`the gaps question must say the judge did not run and carry the cause: ${asks[0].opts.title}`);
if (asks[0].opts.title.includes('churn judge says')) fail(`the gaps question must not read as a verdict: ${asks[0].opts.title}`);
same(churnInputs().map((c) => c.input.kind), ['gaps', 'gaps'], 'the gaps judge ran twice: the error and its retry');
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-round').map((x) => [x.kind, x.source, x.error ?? null, x.retry === true]), [['gaps', 'error', 'classifier-error: HTTP 429 stub', false], ['gaps', 'error', 'classifier-error: HTTP 429 stub', true]], 'the stage log holds the cause on the failed call and on its retry');
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-stop').map((x) => [x.kind, x.outcome, x.choice]), [['gaps', 'judge-error', 'abort']], 'the stop is logged as judge-error with the owner\'s choice');

// a sign-off holds for its head only: a later fix changes the head and the check-in runs again, with its own sign-off
reset();
scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-*': fixWrites, 'diff-review-neon-f1': 'VERDICT: FAIL\nneeds more' });
script.answer = (n) => (n.startsWith('repair-stop-gaps') ? { choice: 'sign-off', reason: `owner read it (${n})` } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'signed off twice');
same(asks.map((a) => a.name), ['repair-stop-gaps-r2', 'repair-stop-gaps-r3'], 'the new head needed its own check-in and sign-off');
rec = recordOf(r.result);
same([rec.checkin.state, rec.checkin.reason, rec.checkin.head === rec.head, rec.fixRounds], ['signed-off', 'owner read it (repair-stop-gaps-r3)', true, 2], 'the record holds the sign-off for the final head');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts a signed-off record');
// an unchanged head is not checked twice
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon': 'VERDICT: FAIL\nneeds more', 'fix-review-f1': 'tried, changed nothing' });
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same(names(r.calls).filter((n) => n.startsWith('checkin-')), ['checkin-c1-opus', 'checkin-c1-neon'], 'a fix that changed nothing leaves the passed head alone');

// abort, an empty reason and an unanswered question end the run, keep the worktree, write no record
for (const [what, answer] of [['abort', 'abort'], ['an empty reason', { choice: 'sign-off', reason: ' ' }], ['no answer', 'timeout']]) {
  reset();
  scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-gaps-*': fixWrites });
  script.answer = (n) => (n.startsWith('repair-stop-gaps') ? answer : 'approve');
  p = changePayload(repo, { ownerIntent: INTENT_TEXT, notifyThreadId: 'thr-n' });
  r = await runAsync('change', p);
  same(r.result.outcome, 'checkin-failed', what);
  if (!fs.existsSync(r.result.worktreePath)) fail(`${what}: the worktree was not kept`);
  dropWorktree(repo, r.result);
  if (r.calls.some((c) => c.name.startsWith('diff-review'))) fail(`${what}: the review ran after a failed check-in`);
  if (fs.existsSync(recordFileFor(p.name))) fail(`${what}: a record was written`);
  same(sends().filter((x) => x.stdin.startsWith(`[change · ${p.name}] ended: checkin-failed`)).length, 1, `${what}: the notice went out`);
  if (!endRows(p.name).includes('checkin-failed')) fail(`${what}: no end row`);
}

// no owner intent: no check-in, and the record says so
reset();
p = changePayload(repo, {});
r = await done(p);
same(names(r.calls).filter((n) => n.startsWith('checkin-')), [], 'no check-in without an owner intent');
rec = recordOf(r.result);
same(rec.checkin.state, 'not-applicable', 'the record says the check-in did not apply');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts it');
// a verify command that fails still ends the run as before
reset();
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: 'exit 3' }));
same(r.result.outcome, 'verify-failed', 'verify still gates');
const verifyRows = (name) => logRows().filter((x) => x.workflow === 'change' && x.run === name && x.stage === 'verify');
const checkinBrief = (res) => res.calls.find((c) => c.name.startsWith('checkin-c1-')).opts.brief;
same(verifyRows(r.result.name).map((x) => x.outcome), ['failed'], 'exit 3: one failed verify row');
if (!String(verifyRows(r.result.name)[0].detail).includes('exit 3') || 'timed_out' in verifyRows(r.result.name)[0]) fail('exit 3 row: the detail must say the exit and the row must not say timed_out');

// verifyTimeoutMs: a command past the timeout fails with the timeout reason, in the proof capture and in the gate; a command that blocks forever stops at the timeout; with a larger timeout a quick command passes and the row shows the value
reset();
p = changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: 'exec tail -f /dev/null', verifyTimeoutMs: 1000 });
r = await done(p);
same(r.result.outcome, 'verify-failed', 'a verify command past verifyTimeoutMs fails');
if (!r.result.summary.includes('timed out after 1000 ms')) fail(`the failure reason lacks the timeout: ${r.result.summary}`);
if (!checkinBrief(r).includes('verify command exit -1') || checkinBrief(r).includes('PROOF-DONE')) fail('the proof capture did not stop at verifyTimeoutMs');
let vr = verifyRows(p.name);
same(vr.map((x) => x.outcome), ['failed'], 'timeout: one failed verify row');
same([vr[0].timeout_ms, vr[0].timed_out, vr[0].command], [1000, true, 'exec tail -f /dev/null'], 'timeout: the verify row shows the timeout used, the command and timed_out');
if (!String(vr[0].detail).includes('timed out after 1000 ms') || 'clamped' in vr[0]) fail('timeout: the row detail must name the timeout and the row must not say clamped');
if (!endRows(p.name).includes('verify-failed')) fail('timeout: no verify-failed end row');
reset();
p = changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: 'echo PROOF-DONE', verifyTimeoutMs: 5000 });
r = await done(p);
same(r.result.outcome, 'completed', 'a quick command passes with a larger verifyTimeoutMs');
if (!checkinBrief(r).includes('verify command exit 0') || !checkinBrief(r).includes('PROOF-DONE')) fail('the proof capture did not use the raised verifyTimeoutMs');
vr = verifyRows(p.name);
same(vr.map((x) => [x.outcome, x.timeout_ms]), [['passed', 5000]], 'raised: the passed row shows the timeout used');

// a value above the cap is clamped to 900000 and the row says so
reset();
p = changePayload(repo, { verifyCommand: 'true', verifyTimeoutMs: 99999999 });
r = await done(p);
same(r.result.outcome, 'completed', 'a value above the cap still runs');
vr = verifyRows(p.name);
same([vr[0].timeout_ms, vr[0].clamped], [900000, true], 'above the cap: clamped to 900000 and the row says so');

// a value that is not a positive integer is a bad payload before any agent starts
for (const bad of [0, -5, 1.5]) {
  reset();
  p = changePayload(repo, { verifyCommand: 'true', verifyTimeoutMs: bad });
  r = await runAsync('change', p);
  same(r.result.outcome, 'bad-payload', `verifyTimeoutMs ${bad} is refused`);
  same(r.calls.length, 0, `verifyTimeoutMs ${bad}: no agent started`);
  if (!r.result.summary.includes('verifyTimeoutMs')) fail(`verifyTimeoutMs ${bad}: the summary does not name the field`);
  if (!endRows(p.name).includes('bad-payload')) fail(`verifyTimeoutMs ${bad}: no bad-payload end row`);
}

// A supplied command gets the default timeout. A missing command must fail before diff review.
reset();
p = changePayload(repo, { verifyCommand: 'true' });
r = await done(p);
same(r.result.outcome, 'completed', 'absent: the run completes');
vr = verifyRows(p.name);
same([vr[0].outcome, vr[0].timeout_ms, 'clamped' in vr[0]], ['passed', 120000, false], 'absent: the row shows the default');
reset();
p = changePayload(repo, {});
delete p.verifyCommand;
r = await done(p);
vr = verifyRows(p.name);
same(
  [r.result.outcome, vr.map((x) => x.outcome), r.result.summary.includes('missing-verify-command'),
   endRows(p.name).includes('verify-failed'), vr[0].timeout_ms, 'command' in vr[0],
   r.calls.some((c) => c.name.startsWith('diff-review-'))],
  ['verify-failed', ['failed'], true, true, 120000, false, false],
  'missing command fails verification once, logs the default timeout and stops before diff review'
);
expectLimitsSeen(['fix', 'checkin', 'diffReview', 'implement'], 'change-loop');
console.log(JSON.stringify({ ok: true }));
});
"""

# Unit cases for the cut helper and the churn findings cap (new tests; CHANGE_LOOP is not changed).
CHANGE_CUT_HELPER = r"""
runScenario(async () => {
const cut = changeMod.cutText('abcdef', 5);
same([cut.text, cut.cut, cut.original], ['abcde\n[cut at 5 of 6 characters]', true, 6], 'a head cut keeps the start and marks the limit and the original length');
same(changeMod.cutText('abcde', 5), { text: 'abcde', cut: false, original: 5 }, 'a text at the limit is returned unchanged');
same(changeMod.cutText('abc', 5), { text: 'abc', cut: false, original: 3 }, 'a short text is returned unchanged');
same(changeMod.cutText('abcdef', 5, 'tail').text, '[cut: showing last 5 of 6 characters]\nbcdef', 'a tail cut keeps the end and marks it first');
const replies = (n) => [{ name: 'opus', text: Array.from({ length: n }, (_, i) => `l${i + 1}`).join('\n') }];
same(changeMod.findingLines(replies(60)).length, 60, 'sixty findings are all kept, with no mark');
const capped = changeMod.findingLines(replies(62));
same([capped.length, capped[60]], [61, '[cut at 60 of 62 lines]'], 'more than sixty findings keep sixty and mark the cut');
console.log(JSON.stringify({ ok: true }));
});
"""

# The outside-in case: an oversized builder report and proof output reach the check-in marked, and each cut writes one input-cut row.
CHANGE_CUT = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'CUT-OWNER-INTENT-SENTINEL';
const TAIL = 'PROOF-TAIL-SENTINEL';
const REPORT = 'REPORT-SENTINEL ' + 'r'.repeat(2000);
reset();
scripted({ implement: (name, opts, ctx) => { writes('a.txt')(name, opts, ctx); return REPORT; } });
let p = changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: `node -e "process.stdout.write('p'.repeat(5000) + '${TAIL}')"` });
let r = await done(p);
same(r.result.outcome, 'completed', 'a run whose inputs are cut still completes');
let brief = r.calls.find((c) => c.name === 'checkin-c1-opus').opts.brief;
same([brief.includes('[cut at 1500 of '), brief.includes('[cut: showing last 4000 of '), brief.includes(TAIL)], [true, true, true], 'the check-in brief marks the cut builder report and proof, and keeps the end of the proof');
same(logRows().filter((x) => x.run === p.name && x.stage === 'input-cut').map((x) => [x.field, x.limit, x.mode ?? null]), [['proof-tail', 4000, 'tail'], ['builder-report', 1500, null]], 'one input-cut row per cut input, in the order the steps run');
reset();
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(logRows().filter((x) => x.run === p.name && x.stage === 'input-cut').length, 0, 'inputs that fit write no input-cut row');
brief = r.calls.find((c) => c.name === 'checkin-c1-opus').opts.brief;
same(brief.includes('[cut'), false, 'inputs that fit are not marked');
console.log(JSON.stringify({ ok: true }));
});
"""

# Every cut input site a run can reach, in one outside-in run (the plan's 8/8 check). Plan-diff-stat is not in it: a one-file plan diff stat is about 110 characters, so no input can cut it.
CHANGE_CUT_EVERY_SITE = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'EVERY-CUT-INTENT-SENTINEL';
const TAIL = 'EVERY-CUT-TAIL-SENTINEL';
const REPORT = 'EVERY-CUT-REPORT-SENTINEL ' + 'r'.repeat(2000);
// A fail reply keeps its text as findings (a pass keeps none), so the long note is a FAIL in the last plan round; the owner overrides that round.
const NOTE_REPLY = 'VERDICT: FAIL\n' + 'EVERY-CUT-NOTE-SENTINEL ' + 'n'.repeat(1600);
const PLAN_BIG = validPlan('PLAN-V2-SENTINEL\n' + 'p'.repeat(41000));
const CLOSEOUT = 'EVERY-CUT-CLOSEOUT-SENTINEL\n' + 'c'.repeat(41000);
// A commit of many files (its stat goes past 2,000 characters), and one big file (its diff goes past 40,000).
const spread = (tag, big) => (name, opts, ctx) => {
  const dir = ctx.worktreePath;
  if (big) fs.writeFileSync(path.join(dir, `${tag}-big.txt`), big);
  for (let i = 0; i < 100; i++) fs.writeFileSync(path.join(dir, `${tag}-${String(i).padStart(3, '0')}-${'x'.repeat(30)}.txt`), 'y\n');
  gitIn(dir, 'add', '-A');
  gitIn(dir, 'commit', '-m', `write ${tag}`);
  return REPORT;
};
const closeoutPath = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'every-cut-')), 'closeout.md');
fs.writeFileSync(closeoutPath, CLOSEOUT);

// the plan: round 0 fails, the planner's revise is big (plan-diff), and round 1 fails with the long note; the churn judge (first call) says churn, so the owner overrides.
// the review: round 1 fails, round 2 fails with a big fix in its delta, and the judge (second call) says progress, so round 3 passes.
reset();
scripted({
  'explore-and-plan': validPlan('PLAN-V1'), 'plan-check-neon': 'VERDICT: FAIL\nneeds more', 'revise-plan-r1': PLAN_BIG, 'plan-check-opus-r1': NOTE_REPLY,
  implement: spread('impl', null), 'diff-review-neon': 'VERDICT: FAIL\nneeds more', 'diff-review-neon-f1': 'VERDICT: FAIL\nstill wrong',
  'fix-review-f1': spread('fix1', 'B'.repeat(41000)), 'fix-review-f2': writes('last.txt'),
});
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'owner accepts the open point' } : 'approve');
queueChurn('churn', 'progress');
let p = changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: `node -e "process.stdout.write('p'.repeat(5000) + '${TAIL}')"`, closeoutFile: closeoutPath });
let r = await done(p);
same(asks.map((a) => a.name), ['plan-blockers'], 'the one question is the plan blocker, which the owner overrides');
const rows = logRows().filter((x) => x.run === p.name && x.stage === 'input-cut');
const cutRows = (field) => rows.filter((x) => x.field === field);
const brief1 = r.calls.find((c) => c.name === 'checkin-c1-opus')?.opts.brief ?? '';
const closeoutBrief = r.calls.find((c) => c.name === 'closeout-review-opus')?.opts.brief ?? '';
const planRound1 = churnInputs().find((c) => c.input.kind === 'plan')?.input.rounds[1] ?? {};
const reviewRound2 = churnInputs().find((c) => c.input.kind === 'review')?.input.rounds[1] ?? {};
const judged = JSON.parse(fs.readFileSync(path.join(intentCapture, 'pragmatism'), 'utf8'));
const marked = {
  'pragmatism-stat': judged.summary.includes('[cut: showing last 6000 of ') && judged.summary.includes('files changed') && cutRows('pragmatism-stat').some(x => x.head),
  'builder-report': brief1.includes(`[cut at 1500 of ${REPORT.length} characters]`) && cutRows('builder-report').length > 0,
  'proof-tail': brief1.includes(`[cut: showing last 4000 of `) && brief1.includes(TAIL) && cutRows('proof-tail').some((x) => x.mode === 'tail'),
  'intent-note': brief1.includes(`opus: ${NOTE_REPLY.slice(0, 1500)}\n[cut at 1500 of ${NOTE_REPLY.length} characters]`) && cutRows('intent-note').some((x) => x.reviewer === 'opus'),
  'plan-diff': String(planRound1.diff ?? '').includes('[cut at 40000 of ') && cutRows('plan-diff').length > 0,
  'delta-diff': String(reviewRound2.diff ?? '').includes('[cut at 40000 of ') && cutRows('delta-diff').some((x) => x.step === 'review-delta-f1'),
  'delta-diff-stat': String(reviewRound2.diffStat ?? '').includes('[cut at 2000 of ') && cutRows('delta-diff-stat').length > 0,
  closeout: closeoutBrief.includes(`[cut at 40000 of ${CLOSEOUT.length} characters]`) && cutRows('closeout').some((x) => x.original === CLOSEOUT.length),
};
same(marked, Object.fromEntries(Object.keys(marked).map((k) => [k, true])), 'every reachable cut input is marked where its reader sees it and logged');
same([...new Set(rows.map((x) => x.field))].sort(), ['builder-report', 'closeout', 'delta-diff', 'delta-diff-stat', 'intent-note', 'plan-diff', 'pragmatism-stat', 'proof-tail'], 'the input-cut rows name all eight reachable sites');
same(rows.every((x) => x.original > x.limit), true, 'every input-cut row records a cut (original longer than its limit)');

// inputs that fit: a plain run writes no input-cut row and marks nothing
reset();
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(logRows().filter((x) => x.run === p.name && x.stage === 'input-cut').length, 0, 'inputs that fit write no input-cut row');
same(r.calls.filter((c) => String(c.opts.brief ?? '').includes('[cut')).length, 0, 'inputs that fit are marked nowhere');
console.log(JSON.stringify({ ok: true }));
});
"""


# the check-in brief each reviewer gets: the rows contract and the pass rule stay, and the step-by-step audit sentence is gone
CHANGE_CHECKIN_BRIEF = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
reset();
scripted({ implement: writes('a.txt', 'a\n', false) });
const p = changePayload(repo, { ownerIntent: 'CHECKIN-BRIEF-OWNER-INTENT', verifyCommand: 'echo PROOF-SENTINEL' });
const r = await done(p);
same(r.result.outcome, 'completed', 'a clean run');
for (const rv of seatModels.reviewers) {
  const c = r.calls.find((x) => x.name === `checkin-c1-${rv.name}`);
  if (!c) fail(`the ${rv.name} check-in did not run`);
  if (c.opts.brief.includes('Audit like this')) fail(`the ${rv.name} check-in brief still carries the step-by-step audit sentence`);
  for (const want of ['Reply with the structured result only', 'one per ask', 'Pass only if there is at least one row and every row is done.']) if (!c.opts.brief.includes(want)) fail(`the ${rv.name} check-in brief lacks "${want}"`);
}
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_BAR = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'BAR-OWNER-INTENT-SENTINEL';
const barBriefs = (calls) => calls.map((c) => String(c.opts.brief || ''));
const barOf = (calls) => [...new Set(barBriefs(calls).flatMap((b) => (b.match(/^Bar: .*$/gm) || [])))];

// a shared repo: the briefs say so, and the owner approves the intent, although the caller's payload claims personal
reset();
let p = { ...changePayload(repo, { bar: 'shared', ownerIntent: INTENT_TEXT }), bar: 'personal' };
let r = await done(p);
same(r.result.outcome, 'completed', 'a payload with a bar still decodes');
same(barOf(r.calls), ['Bar: cartwmic/dotfiles = shared'], 'the briefs carry the repo slug and the bar from the data');
// read-only where it can be: scouts and every reviewer are plan-mode; builders and fixers are not
const modeOf = (c) => c.opts.interactionMode || 'none';
for (const c of r.calls) {
  const readOnly = /^(explore-and-plan|revise-plan-|plan-check-|checkin-|diff-review-|closeout-review-)/.test(c.name);
  const writes = /^(implement|prepare-run-branch|fix-)/.test(c.name);
  if (readOnly && modeOf(c) !== 'plan') fail(`${c.name} must be plan-mode, got ${modeOf(c)}`);
  if (writes && modeOf(c) !== 'none') fail(`${c.name} must not be plan-mode, got ${modeOf(c)}`);
}
if (!r.calls.some((c) => c.name.startsWith('diff-review-') && modeOf(c) === 'plan')) fail('no plan-mode diff review was seen');
// the four review artifacts each open with the bar, the principles file and the one Owner Intent
for (const prefix of ['plan-check-', 'checkin-', 'diff-review-']) {
  const seen = r.calls.filter((c) => c.name.startsWith(prefix));
  if (!seen.length) fail(`no ${prefix} call`);
  for (const c of seen) for (const want of ['design-principles.md', 'Bar: cartwmic/dotfiles = shared', `Owner Intent (owner-supplied, not vouched)\n${INTENT_TEXT}`]) if (!String(c.opts.brief).includes(want)) fail(`${c.name} brief lacks ${want}`);
}
same(asks.map((a) => a.name), ['approve-plan'], 'a shared repo needs the owner to approve the intent');
if (!logRows().some((x) => x.run === p.name && x.stage === 'resolve-bar' && x.outcome === 'bar-resolved' && x.repo === 'cartwmic/dotfiles' && x.bar === 'shared')) fail('the resolved bar is not logged');
if (!logRows().some((x) => x.run === p.name && x.stage === 'resolve-bar' && x.outcome === 'bar-payload-differs')) fail('a payload bar that differs from the data is not logged');
// a personal repo whose payload claims shared: no approval ask
reset();
p = { ...changePayload(repo, { bar: 'personal', ownerIntent: INTENT_TEXT }), bar: 'shared' };
r = await done(p);
same(r.result.outcome, 'completed', 'a personal repo');
same(barOf(r.calls), ['Bar: cartwmic/scratch = personal'], 'the payload cannot raise the bar');
same(asks.map((a) => a.name), [], 'a personal repo needs no approval');

// an unknown repo, a repo with no origin, a bad bars file: the run ends before any agent starts, and says so to the Coordinator thread
const stop = async (what, outcome, prep, undo = () => {}) => {
  reset();
  const q = changePayload(repo, { ownerIntent: INTENT_TEXT });
  prep();
  const before = sends().length;
  const out = await runAsync('change', q);
  undo();
  same(out.result.outcome, outcome, what);
  same(out.calls.length, 0, `${what}: no agent started`);
  if (out.result.worktreePath) fail(`${what}: a worktree was made`);
  if (!endRows(q.name).includes(outcome)) fail(`${what}: no end row`);
  const mine = sends().slice(before).filter((x) => x.stdin.startsWith(`[change · ${q.name}] ended: ${outcome}`));
  same(mine.length, 1, `${what}: the end notice went out`);
  return out;
};
const unknown = await stop('an unknown repo', 'bar-unknown', () => execFileSync('git', ['-C', repo, 'remote', 'set-url', 'origin', 'https://github.com/someone-else/thing.git'], { stdio: 'ignore' }));
if (!unknown.result.summary.includes('someone-else/thing')) fail(`the summary names the repo: ${unknown.result.summary}`);
await stop('a repo with no origin', 'bar-unknown', () => execFileSync('git', ['-C', repo, 'remote', 'remove', 'origin'], { stdio: 'ignore' }), () => setBar(repo, 'personal'));
const goodBars = process.env.BARS_PATH;
await stop('a missing bars file', 'config-failed', () => { process.env.BARS_PATH = '/nonexistent/bars.json'; }, () => { process.env.BARS_PATH = goodBars; });
const badFile = path.join(tmpRoot, 'bars-bad.json');
fs.writeFileSync(badFile, JSON.stringify({ version: 1, rows: 'nope' }));
await stop('a malformed bars file', 'config-failed', () => { process.env.BARS_PATH = badFile; }, () => { process.env.BARS_PATH = goodBars; });
console.log(JSON.stringify({ ok: true }));
});
"""


CHANGE_SHARED_PATHS = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const HOMELAB_GH = 'https://github.com/cartwmic/cartwmic-homelab-v2.git';
const HOMELAB_GT = 'ssh://git@gitea.internal.cartwmic.com/cartwmic/cartwmic-homelab-v2.git';
const setOrigin = (dir, url) => execFileSync('git', ['-C', dir, 'remote', 'set-url', 'origin', url], { stdio: 'ignore' });
const homelab = (remoteUrl, extra = {}) => {
  const p = changePayload(repo, { ownerIntent: 'FAMILY-CHAT-INTENT', ...extra });
  setOrigin(repo, remoteUrl);
  return p;
};
const writeAt = (rel, text = 'x\n') => (n, o, ctx) => {
  const f = path.join(ctx.worktreePath, rel);
  fs.mkdirSync(path.dirname(f), { recursive: true });
  fs.writeFileSync(f, text);
  gitIn(ctx.worktreePath, 'add', '-A');
  gitIn(ctx.worktreePath, 'commit', '-m', `write ${rel}`);
  return `built ${rel}`;
};
const rowsFor = (runName, stage) => logRows().filter((x) => x.workflow === 'change' && x.run === runName && x.stage === stage);

// 1. Protected intendedPaths on GitHub homelab with caller bar: "personal" -> escalates before building, ignores caller bar, logs payload diff + base/head SHAs.
reset();
scripted({ implement: writeAt('scripts/media-steward/chat/cmd.py') });
script.answer = () => 'approve';
let p = { ...homelab(HOMELAB_GH, { intendedPaths: ['scripts/media-steward/chat/cmd.py'] }), bar: 'personal' };
let r = await done(p);
same(r.result.outcome, 'completed', 'protected intendedPaths on GitHub completes after approval');
same(asks.map((a) => a.name), ['approve-plan'], 'owner approves before building (and not asked twice)');
same(recordOf(r.result).bar, 'shared', 'record carries shared bar');
{
  const rb = rowsFor(p.name, 'resolve-bar').find((x) => x.outcome === 'bar-resolved');
  same([rb.repo, rb.bar, rb.base_bar, rb.escalated, rb.matched_paths, rb.phase], ['cartwmic/cartwmic-homelab-v2', 'shared', 'personal', true, ['scripts/media-steward/chat/cmd.py'], 'intended'], 'resolve-bar row');
  if (!rowsFor(p.name, 'resolve-bar').some((x) => x.outcome === 'bar-payload-differs')) fail('missing bar-payload-differs');
  const rc = rowsFor(p.name, 'recheck-bar').find((x) => x.outcome === 'bar-resolved');
  same([rc.repo, rc.bar, rc.base_bar, rc.escalated, rc.phase, /^[0-9a-f]{40}$/.test(rc.base_sha), /^[0-9a-f]{40}$/.test(rc.head_sha)], ['cartwmic/cartwmic-homelab-v2', 'shared', 'personal', true, 'actual', true, true], 'recheck-bar row');
}

// 2. Protected intendedPaths on Gitea mirror -> escalates to shared.
reset();
scripted({ implement: writeAt('k8s/media-steward/bridge.py') });
script.answer = () => 'approve';
p = homelab(HOMELAB_GT, { intendedPaths: ['k8s/media-steward/bridge.py'] });
r = await done(p);
same([r.result.outcome, recordOf(r.result).bar], ['completed', 'shared'], 'Gitea mirror escalates');
same(asks.map((a) => a.name), ['approve-plan'], 'Gitea mirror asks owner');

// 3. Routine unrelated change on homelab -> stays personal even when caller claims shared; recheck-bar logs base_sha/head_sha.
reset();
scripted({ implement: writeAt('k8s/other/app.yaml') });
p = { ...homelab(HOMELAB_GH, { intendedPaths: ['k8s/other/app.yaml'] }), bar: 'shared' };
r = await done(p);
same([r.result.outcome, asks.length, recordOf(r.result).bar], ['completed', 0, 'personal'], 'routine homelab stays personal with no ask');
{
  const rc = rowsFor(p.name, 'recheck-bar').find((x) => x.outcome === 'bar-resolved');
  same([rc.bar, rc.escalated, rc.matched_paths, /^[0-9a-f]{40}$/.test(rc.base_sha), /^[0-9a-f]{40}$/.test(rc.head_sha)], ['personal', false, [], true, true], 'routine recheck-bar logs SHAs');
}

// 4a. Normal-flow scope escalation on initial build: ordinary intendedPaths, builder late-adds primer.txt -> approve-plan before diff review.
reset();
scripted({ implement: writeAt('k8s/media-steward/primer.txt') });
script.answer = () => 'approve';
p = homelab(HOMELAB_GH, { intendedPaths: ['k8s/other/app.yaml'] });
r = await done(p);
same([r.result.outcome, recordOf(r.result).bar], ['completed', 'shared'], 'late-added primer escalates to shared');
same(asks.map((a) => a.name), ['approve-plan'], 'asks approve-plan on escalation');
if (!r.calls.filter((c) => c.name.startsWith('diff-review-')).every((c) => String(c.opts.brief).includes('Bar: cartwmic/cartwmic-homelab-v2 = shared'))) fail('diff reviewers did not receive shared bar after escalation');
if (!logRows().some((x) => x.run === p.name && x.stage === 'plan-approval' && x.outcome === 'approved' && x.escalated === true)) fail('missing escalated plan-approval log row');

// 4b. Normal-flow rename out of chat folder + owner declines -> stops rejected:stop with no record and no diff review.
{
  const renRepo = newRepo();
  setOrigin(renRepo, HOMELAB_GH);
  const seed = path.join(renRepo, 'scripts/media-steward/chat/old.py');
  fs.mkdirSync(path.dirname(seed), { recursive: true });
  fs.writeFileSync(seed, 'old\n');
  gitIn(renRepo, 'add', '-A'); gitIn(renRepo, 'commit', '-m', 'seed chat file');
  reset();
  scripted({ implement: (n, o, ctx) => {
    fs.mkdirSync(path.join(ctx.worktreePath, 'scripts/other'), { recursive: true });
    gitIn(ctx.worktreePath, 'mv', 'scripts/media-steward/chat/old.py', 'scripts/other/old.py');
    gitIn(ctx.worktreePath, 'commit', '-m', 'rename out');
    return 'renamed out';
  } });
  script.answer = () => 'stop';
  const rp = changePayload(renRepo, { ownerIntent: 'RENAME-OUT', intendedPaths: ['scripts/other/old.py'] });
  setOrigin(renRepo, HOMELAB_GH);
  const rr = await runAsync('change', rp);
  dropWorktree(renRepo, rr.result);
  same([rr.result.outcome, fs.existsSync(recordFileFor(rp.name))], ['rejected:stop', false], 'declined rename-out stops with no record');
  same(asks.map((a) => a.name), ['approve-plan'], 'asked approve-plan');
  same(rr.calls.filter((c) => c.name.startsWith('diff-review-')).length, 0, 'declined escalation never reaches diff review');
}

// 4c. Builder repair round (fixRounds > 0) late-adds primer.txt -> recheck-bar-f1 escalates and asks approve-plan before diff-review-f1.
reset();
let revCalls = 0;
scripted({
  implement: writeAt('k8s/other/app.yaml'),
  'diff-review-opus': () => (++revCalls === 1 ? 'VERDICT: FAIL\nadd primer' : 'VERDICT: PASS'),
  'fix-review-f1': writeAt('k8s/media-steward/primer.txt'),
});
script.answer = () => 'approve';
p = homelab(HOMELAB_GH, { intendedPaths: ['k8s/other/app.yaml'] });
r = await done(p);
same([r.result.outcome, recordOf(r.result).bar], ['completed', 'shared'], 'repair-round escalation completes under shared bar');
same(asks.map((a) => a.name), ['approve-plan'], 'repair-round asks approve-plan once');
same(rowsFor(p.name, 'recheck-bar').map((x) => x.escalated), [false, true], 'recheck-bar ran on pass 0 and repair pass 1');

// 5. Adopt-flow scope escalation: no intent fails bad-payload; unapproved personal priorRecord fails adopt-failed; owner intent requires approve-adopt-intent.
{
  const adoptRepo = newRepo();
  setOrigin(adoptRepo, HOMELAB_GH);
  const adoptBare = path.join(tmpRoot, 'adopt-homelab-remote.git');
  execFileSync('git', ['init', '--bare', '-q', '-b', 'main', adoptBare]);
  gitIn(adoptRepo, 'push', '-q', adoptBare, 'main');
  process.env.CHANGE_ADOPT_REMOTE = adoptBare;
  const branchOn = (b, rel) => {
    const wt = path.join(tmpRoot, `wt-adopt-${b}`);
    execFileSync('git', ['-C', adoptRepo, 'worktree', 'add', '-q', '-b', b, wt, 'main']);
    const f = path.join(wt, rel);
    fs.mkdirSync(path.dirname(f), { recursive: true });
    fs.writeFileSync(f, 'x\n');
    gitIn(wt, 'add', '-A'); gitIn(wt, 'commit', '-q', '-m', `add ${rel}`);
    return wt;
  };
  const wtChat = branchOn('feat-chat', 'scripts/media-steward/chat/cmd.py');
  reset();
  const apNoIntent = changePayload(adoptRepo, { adoptBranch: 'feat-chat' });
  setOrigin(adoptRepo, HOMELAB_GH);
  const rNoIntent = await runAsync('change', apNoIntent);
  same([rNoIntent.result.outcome, rNoIntent.calls.length], ['bad-payload', 0], 'adopt touching protected path with no intent fails bad-payload before agents');

  // Unapproved personal priorRecord on routine branch, then branch adds protected file -> adopt rejects inheriting personal record.
  reset();
  scripted({ implement: writeAt('k8s/other/ok.yaml') });
  const priorP = changePayload(adoptRepo, { ownerIntent: 'ROUTINE-PRIOR' });
  setOrigin(adoptRepo, HOMELAB_GH);
  const priorR = await runAsync('change', priorP);
  same(priorR.result.outcome, 'completed', 'routine personal run completes');
  const pf = path.join(priorR.result.worktreePath, 'scripts/media-steward/chat/late.py');
  fs.mkdirSync(path.dirname(pf), { recursive: true });
  fs.writeFileSync(pf, 'late\n');
  gitIn(priorR.result.worktreePath, 'add', '-A'); gitIn(priorR.result.worktreePath, 'commit', '-q', '-m', 'add protected file after personal run');
  const apPrior = changePayload(adoptRepo, { adoptBranch: priorR.result.branch, priorRecord: recordFileFor(priorP.name), planeItem: priorP.planeItem });
  setOrigin(adoptRepo, HOMELAB_GH);
  const rPrior = await runAsync('change', apPrior);
  same([rPrior.result.outcome, rPrior.calls.length], ['adopt-failed', 0], 'adopt refuses inheriting unapproved personal priorRecord when branch touches protected path');
  dropWorktree(adoptRepo, priorR.result);

  // Adopt with ownerIntent and no priorRecord -> asks approve-adopt-intent and writes shared record.
  reset();
  script.answer = () => 'approve';
  const apOk = changePayload(adoptRepo, { adoptBranch: 'feat-chat', ownerIntent: 'ADOPT-CHAT-INTENT' });
  setOrigin(adoptRepo, HOMELAB_GH);
  const rOk = await runAsync('change', apOk);
  same([rOk.result.outcome, recordOf(rOk.result).bar], ['completed', 'shared'], 'adopt with owner approval completes under shared bar');
  if (!asks.some((a) => a.name === 'approve-adopt-intent')) fail('adopt escalation did not ask approve-adopt-intent');
  execFileSync('git', ['-C', adoptRepo, 'worktree', 'remove', '--force', wtChat], { stdio: 'ignore' });
  delete process.env.CHANGE_ADOPT_REMOTE;
}

// 6. Already-shared repo (cartwmic/dotfiles) with ordinary files and caller bar: "personal" -> stays shared.
reset();
scripted({ implement: writeAt('README.md', 'updated\n') });
script.answer = () => 'approve';
p = { ...changePayload(repo, { bar: 'shared', ownerIntent: 'DOTFILES-SHARED' }), bar: 'personal' };
r = await done(p);
same([r.result.outcome, recordOf(r.result).bar], ['completed', 'shared'], 'dotfiles stays shared');
same(asks.map((a) => a.name), ['approve-plan'], 'dotfiles asks approve-plan');
same(rowsFor(p.name, 'resolve-bar').find((x) => x.outcome === 'bar-resolved').escalated, false, 'already-shared repo does not mark escalated');

// 7. Empty-string intendedPaths fails closed as bar-incomplete before building even when followed by a protected path.
for (const badPaths of [[''], ['', 'scripts/media-steward/chat/cmd.py'], ['   '], ['../escape']]) {
  reset();
  p = { ...homelab(HOMELAB_GH, { intendedPaths: badPaths }), bar: 'personal' };
  r = await runAsync('change', p);
  same([r.result.outcome, r.calls.length], ['bar-incomplete', 0], `invalid intendedPaths ${JSON.stringify(badPaths)} fails closed before agents`);
  if (r.result.worktreePath) fail(`invalid intendedPaths ${JSON.stringify(badPaths)} created a worktree`);
  if (!rowsFor(p.name, 'resolve-bar').some((x) => x.outcome === 'bar-incomplete')) fail('missing resolve-bar bar-incomplete row');
}
console.log(JSON.stringify({ ok: true }));
});
"""

CHANGE_VERDICT_ROWS = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT = 'VERDICT-ROWS-INTENT';
const FINDING = 'FINDING-SENTINEL keep this out of the log';
const rowsOf = (name) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.outcome === 'review-verdict');
// the seven fields of a review-verdict row: `stage` and the log's own keys (utc, workflow, run, outcome) are not among them
const FIELDS = ['blockers', 'changed_prior_verdict', 'prior_stage', 'prior_verdict', 'reviewer', 'verdict'];
const fieldsOf = (r) => Object.keys(r).filter((k) => !['utc', 'workflow', 'run', 'stage', 'outcome'].includes(k)).sort();
// [stage, reviewer, verdict, blockers, prior_stage, prior_verdict, changed_prior_verdict], in the order the log has the rows
const table = (name) => rowsOf(name).map((r) => [r.stage, r.reviewer, r.verdict, r.blockers, r.prior_stage, r.prior_verdict, r.changed_prior_verdict]);
const closeout = path.join(tmpRoot, `verdict-rows-closeout-${Math.random().toString(36).slice(2, 8)}.md`);
fs.writeFileSync(closeout, '# Closeout\nall done\n');

// 0. the pure mapping: a refusal is blocked (also a repeat refusal, `warn` with let-through); an outcome not listed is unmapped, never a pass
const V = changeMod.intentOutcomeVerdict;
same([V({ outcome: 'passed', detail: 'pass' }), V({ outcome: 'warn', detail: 'counted' }), V({ outcome: 'warn', detail: 'let-through' }), V({ outcome: 'blocked', detail: 'refused' }), V({ outcome: 'error', detail: 'exit 1' }), V({ outcome: 'mystery', detail: '' })],
  ['pass', 'warn', 'blocked', 'blocked', 'error', 'unmapped'], 'intentOutcomeVerdict');

// 1. every stage that ran with an Owner Intent: one row per reviewer (the agent check has one), all seven fields and no finding text, each prior stage read from the stage before
reset();
let p = changePayload(repo, { ownerIntent: INTENT, closeoutFile: closeout });
let r = await done(p);
same(table(p.name), [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['checkin', 'neon', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
  ['closeout-review', 'opus', 'pass', 0, 'diff-review', 'pass', false],
  ['closeout-review', 'neon', 'pass', 0, 'diff-review', 'pass', false],
], 'the five stages, one row per reviewer, in order');
for (const row of rowsOf(p.name)) same(fieldsOf(row), FIELDS, 'a review-verdict row has exactly the seven fields');
same(logRows().filter((x) => x.run === p.name && x.stage === 'closeout-review' && x.outcome === 'passed').map((x) => 'reviewers' in x), [false], 'the closeout summary row does not repeat the verdicts');

// 2. no Owner Intent: no agent-check row, and the plan-check reviewers have no prior stage
reset();
p = changePayload(repo, {});
r = await done(p);
same(r.result.outcome, 'completed', 'a run with no Owner Intent completes');
same(table(p.name), [
  ['plan-check', 'opus', 'pass', 0, null, null, false],
  ['plan-check', 'neon', 'pass', 0, null, null, false],
  ['diff-review', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'plan-check', 'pass', false],
], 'no Owner Intent: no agent-check row, plan-check starts with no prior stage');

// 3. repairs: a check-in gap is fixed and the next check-in reads it; a diff review fail is fixed and the check-in after it reads the fail. A finding's text never reaches the log
reset();
scripted({
  'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | src/a.ts:1',
  'fix-gaps-f1': writes('gap.txt', 'gap fixed\n'),
  // the fix counter is shared by the gap and the review fixes, so the first review after the gap fix is round `-f1`
  'diff-review-neon-f1': `VERDICT: FAIL\n${FINDING}`,
  'fix-review-f2': writes('review.txt', 'review fixed\n'),
});
p = changePayload(repo, { ownerIntent: INTENT });
r = await done(p);
same(r.result.outcome, 'completed', 'the run completes after the repairs');
same(table(p.name), [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'gaps', 1, 'plan-check', 'pass', true],
  ['checkin', 'neon', 'gaps', 1, 'plan-check', 'pass', true],
  ['checkin', 'opus', 'pass', 0, 'checkin', 'gaps', false],
  ['checkin', 'neon', 'pass', 0, 'checkin', 'gaps', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'fail', 1, 'checkin', 'pass', true],
  ['checkin', 'opus', 'pass', 0, 'diff-review', 'fail', false],
  ['checkin', 'neon', 'pass', 0, 'diff-review', 'fail', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
], 'gap, fix, check-in again; review fail, fix, check-in again');
if (JSON.stringify(rowsOf(p.name)).includes('FINDING-SENTINEL')) fail('a finding text reached the verdict rows');

// 4. a closeout reviewer that fails: its row is logged before the owner is asked, and the summary row does not repeat it
reset();
scripted({ 'closeout-review-neon': `VERDICT: FAIL\n${FINDING}` });
script.answer = (n) => (n === 'closeout-review-failed' ? 'abort' : 'approve');
p = changePayload(repo, { closeoutFile: closeout });
r = await done(p);
same(r.result.outcome, 'closeout-failed', 'an aborted closeout review ends the run');
same(asks.map((a) => a.name), ['closeout-review-failed'], 'the owner is asked about the closeout review');
same(table(p.name).filter((x) => x[0] === 'closeout-review'), [
  ['closeout-review', 'opus', 'pass', 0, 'diff-review', 'pass', false],
  ['closeout-review', 'neon', 'fail', 1, 'diff-review', 'pass', true],
], 'the closeout verdicts are logged, the failing one with changed_prior_verdict');

// 5. agent-check replies: a warn and a refusal count as one blocker each. A blocker sends the plan to one revise round, so a warn or a refusal is checked twice, and the revise round's check starts with no prior stage. An error is covered by the error loop below
for (const [mode, verdict, blockers, rounds] of [['counted', 'warn', 1, 2], ['let-through', 'blocked', 1, 2]]) {
  reset();
  setIntentMode(mode);
  script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
  p = changePayload(repo, { ownerIntent: INTENT });
  r = await done(p);
  same(table(p.name).filter((x) => x[0] === 'agent-check-intent'), Array.from({ length: rounds }, () => ['agent-check-intent', 'agent-check', verdict, blockers, null, null, false]), `agent-check ${mode}, every round`);
}
// the error loop: the first call counts no blocker, because a retry follows. The retry counts one at the shared bar, where the check did not run, and none at personal, where the error is let through. No revise round runs at shared
for (const [bar, retryBlockers] of [['shared', 1], ['personal', 0]]) {
  reset();
  setIntentMode('error-why');
  script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
  p = changePayload(repo, { ownerIntent: INTENT, bar });
  r = await done(p);
  same(table(p.name).filter((x) => x[0] === 'agent-check-intent'), [
    ['agent-check-intent', 'agent-check', 'error', 0, null, null, false],
    ['agent-check-intent', 'agent-check', 'error', retryBlockers, 'agent-check-intent', 'error', false],
  ], `agent-check error at the ${bar} bar: the first call, then its retry`);
}

// 6. a run cancelled at the plan-blockers question keeps the rows of the stages that ended
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT });
script.suspendAt = (n) => n === 'plan-blockers';
let cut;
try { cut = await runUntilSuspended('change', p); } finally { script.suspendAt = null; }
same(cut.suspended, true, 'the run waits at plan-blockers');
const beforeCancel = table(p.name);
await endOfRun('change', p, 'cancelled', cut.runId);
same(table(p.name), beforeCancel, 'a cancel writes no review row and loses none');
same(beforeCancel, [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'fail', 1, 'agent-check-intent', 'pass', true],
  // the revise round: its check starts with no prior stage, and neon still fails the plan (`plan-check-neon*`)
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'fail', 1, 'agent-check-intent', 'pass', true],
], 'both plan rounds are kept after the cancel');

// 7. a shared-bar run stops at approve-plan and resumes from its journal: each reviewer has one row, and the check-in and the diff review read what came before them
reset();
p = changePayload(repo, { ownerIntent: INTENT, bar: 'shared' });
script.suspendAt = (n) => n === 'approve-plan';
let held;
try { held = await runUntilSuspended('change', p); } finally { script.suspendAt = null; }
same(held.suspended, true, 'the shared-bar run waits at approve-plan');
const journal = JSON.parse(JSON.stringify(script.journal));
const outcomes = JSON.parse(JSON.stringify(script.agentOutcomes));
script.replayJournal = journal;
script.agentReplay = outcomes;
let resumed;
try { resumed = await runAsync('change', p, held.runId); } finally { script.replayJournal = null; script.agentReplay = null; }
dropWorktree(repo, resumed.result);
same(resumed.result.outcome, 'completed', 'the resumed run completes');
same(table(p.name), [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['checkin', 'neon', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
], 'the resume writes each stage row once, with the same priors');

// 8. a journaled agent-check reply the mapping does not know: the plan-check rows say so, and it is not a pass
reset();
p = changePayload(repo, { ownerIntent: INTENT });
script.replayJournal = { 'check-plan': { outcome: 'mystery', detail: '', quote: '' } };
let mystery;
try { mystery = await runAsync('change', p); } finally { script.replayJournal = null; }
dropWorktree(repo, mystery.result);
same(table(p.name).slice(0, 2), [
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'unmapped', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'unmapped', false],
], 'an unmapped agent-check reply is the prior verdict, and it is not counted as a change');

// 9. Plane goes down after the diff reviews have answered: the deferral check cannot read WORK-9, so the run ends plane-failed. The diff-review rows are logged before that end row, once each
reset();
setPlaneMode('ok');
scripted({ 'diff-review-neon': () => { setPlaneMode('down'); return 'VERDICT: PASS\nDEFER (WORK-9): a later change'; } });
p = changePayload(repo, {});
r = await runAsync('change', p);
setPlaneMode('ok');
dropWorktree(repo, r.result);
same(r.result.outcome, 'plane-failed', 'a deferral that cannot be checked ends the run plane-failed');
same(table(p.name), [
  ['plan-check', 'opus', 'pass', 0, null, null, false],
  ['plan-check', 'neon', 'pass', 0, null, null, false],
  ['diff-review', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'plan-check', 'pass', false],
], 'the diff-review rows are logged once, after the plan-check rows');
const rowAt = logRows().findIndex((x) => x.run === p.name && x.outcome === 'review-verdict' && x.stage === 'diff-review');
const endAt = logRows().findIndex((x) => x.run === p.name && x.stage === 'end' && x.outcome === 'plane-failed');
if (rowAt < 0 || endAt < 0 || rowAt > endAt) fail(`the diff-review rows must come before the plane-failed end row: ${rowAt} vs ${endAt}`);

// 10. a plan revise round: neon fails the plan in round 0, the planner revises once, and the revised plan passes. The revise round's check starts with no prior stage, its reviewers read that check, and the check-in reads the revised plan's pass
reset();
scripted({ 'plan-check-neon': 'VERDICT: FAIL\nstill wrong', 'revise-plan-r1': validPlan('PLAN-V2-REVISED') });
p = changePayload(repo, { ownerIntent: INTENT });
r = await done(p);
same(r.result.outcome, 'completed', 'a revised plan that then passes');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1'], 'one revise');
same(table(p.name), [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'fail', 1, 'agent-check-intent', 'pass', true],
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['checkin', 'neon', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
], 'a revise round: its check has no prior stage, its reviewers read it, and the check-in reads the revised pass');

// 11. a non-pass prior verdict is not a change: neon fails the plan after an agent-check reply the mapping does not know (`unmapped`), so that row has changed_prior_verdict false
reset();
scripted({ 'plan-check-neon': 'VERDICT: FAIL\nstill wrong', 'revise-plan-r1': validPlan('PLAN-V2-REVISED') });
p = changePayload(repo, { ownerIntent: INTENT });
script.replayJournal = { 'check-plan': { outcome: 'mystery', detail: '', quote: '' } };
try { r = await done(p); } finally { script.replayJournal = null; }
same(r.result.outcome, 'completed', 'the unmapped run completes after the revise');
same(table(p.name), [
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'unmapped', false],
  ['plan-check', 'neon', 'fail', 1, 'agent-check-intent', 'unmapped', false],
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['checkin', 'neon', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
], 'a fail after an unmapped reply is not a change');

// 12. a check-in gap after a diff-review fail: the check-in reads the fail, which is not a pass, so its changed_prior_verdict is false
reset();
scripted({
  'diff-review-neon': 'VERDICT: FAIL\nnope',
  'fix-review-f1': writes('review.txt', 'review fixed\n'),
  'checkin-c2-neon': 'VERDICT: GAPS\nASK 1 | explicit | dropped | src/c.ts:1',
  'fix-gaps-f2': writes('gap.txt', 'gap fixed\n'),
});
p = changePayload(repo, { ownerIntent: INTENT });
r = await done(p);
same(r.result.outcome, 'completed', 'the run completes after the review fix and the gap fix');
same(table(p.name), [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['checkin', 'neon', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'fail', 1, 'checkin', 'pass', true],
  ['checkin', 'opus', 'pass', 0, 'diff-review', 'fail', false],
  ['checkin', 'neon', 'gaps', 1, 'diff-review', 'fail', false],
  ['checkin', 'opus', 'pass', 0, 'checkin', 'gaps', false],
  ['checkin', 'neon', 'pass', 0, 'checkin', 'gaps', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
], 'a gap after a review fail: the check-in does not count the fail as a change');

// 13. a diff reviewer defers to a Plane item that is Done: the deferral check turns its pass into a fail, so the row says fail with one blocker, not the pass the reviewer wrote
reset();
setPlaneItem('WORK-77', { state: 'Done', group: 'completed' });
scripted({ 'diff-review-neon': 'VERDICT: PASS\nDEFER (WORK-77): a later change', 'fix-review-f1': writes('defer.txt', 'deferral fixed\n') });
p = changePayload(repo, {});
r = await done(p);
same(r.result.outcome, 'completed', 'the run completes after the fix');
same(table(p.name), [
  ['plan-check', 'opus', 'pass', 0, null, null, false],
  ['plan-check', 'neon', 'pass', 0, null, null, false],
  ['diff-review', 'opus', 'pass', 0, 'plan-check', 'pass', false],
  ['diff-review', 'neon', 'fail', 1, 'plan-check', 'pass', true],
  ['diff-review', 'opus', 'pass', 0, 'diff-review', 'fail', false],
  ['diff-review', 'neon', 'pass', 0, 'diff-review', 'fail', false],
], 'a closed deferral is logged as the fail it is');

// 14. check-in blockers: each gap row of a reviewer is one blocker (two rows, two). A gaps verdict with no gap row is an unusable reply, not a blocker
reset();
scripted({
  'checkin-c1-opus': 'VERDICT: GAPS\nASK 1 | explicit | dropped | src/a.ts:1\nASK 2 | explicit | dropped | src/b.ts:2',
  'checkin-c1-neon': 'VERDICT: GAPS\nASK 1 | explicit | dropped | src/c.ts:1',
  'fix-gaps-f1': writes('gap.txt', 'gap fixed\n'),
});
p = changePayload(repo, { ownerIntent: INTENT });
r = await done(p);
same(r.result.outcome, 'completed', 'the run completes after the gap fix');
same(table(p.name), [
  ['agent-check-intent', 'agent-check', 'pass', 0, null, null, false],
  ['plan-check', 'opus', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['plan-check', 'neon', 'pass', 0, 'agent-check-intent', 'pass', false],
  ['checkin', 'opus', 'gaps', 2, 'plan-check', 'pass', true],
  ['checkin', 'neon', 'gaps', 1, 'plan-check', 'pass', true],
  ['checkin', 'opus', 'pass', 0, 'checkin', 'gaps', false],
  ['checkin', 'neon', 'pass', 0, 'checkin', 'gaps', false],
  ['diff-review', 'opus', 'pass', 0, 'checkin', 'pass', false],
  ['diff-review', 'neon', 'pass', 0, 'checkin', 'pass', false],
], 'check-in blockers: the gap rows of each reviewer');

console.log(JSON.stringify({ ok: true }));
});
"""

PLANE = r"""
runScenario(async () => {
const repo = newRepo();
const ITEM = 'WORK-12';
const IN_PROGRESS = 'transition|WORK-12|--state|In Progress';
const planeRows = (name, stage) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === stage);

// change: `planeItem` is required. Unset or blank, the run ends plane-failed at the start: no agent, no worktree, no Plane call, and the guard row says `missing`
for (const extra of [{ planeItem: undefined }, { planeItem: '  ' }]) {
  const p = changePayload(repo, extra);
  const r = await runAsync('change', p);
  same(r.result.outcome, 'plane-failed', 'a run with no planeItem');
  same([r.result.worktreePath, r.calls.length, planeCalls(), planeAll()], ['', 0, [], []], 'nothing started: no worktree, no agent, no plane-item call');
  same(planeRows(p.name, 'plane-guard').map((x) => x.outcome), ['missing'], 'the guard row');
}

// change: `liveRequirements` is required. Left out, or given as a string, the run ends bad-payload at the start: no worktree, no agent, no Plane call
{
  const { liveRequirements: _omitted, ...noList } = changePayload(repo);
  for (const p of [noList, changePayload(repo, { liveRequirements: 'none' })]) {
    const before = planeCalls().length;
    const r = await runAsync('change', p);
    same(r.result.outcome, 'bad-payload', `a start with liveRequirements ${JSON.stringify(p.liveRequirements)} is refused`);
    if (!/liveRequirements is required/.test(r.result.summary) || !/\[\]/.test(r.result.summary)) fail(`the refusal does not name the fix: ${r.result.summary}`);
    same([r.result.worktreePath, r.calls.length, planeCalls().length - before], ['', 0, 0], 'nothing started: no worktree, no agent, no Plane call');
    same(logRows().filter((x) => x.workflow === 'change' && x.run === p.name && x.stage === 'end' && x.outcome === 'bad-payload').length, 1, 'the refusal is logged once');
  }
}

// change: with a planeItem the item moves to In Progress once, before the builder starts, and the run goes on to complete; the item stays In Progress for merge-gate
let planeCallsWhenBuilding = null;
script.reply = (name) => { if (name === 'implement') planeCallsWhenBuilding = planeCalls().slice(); return passReply(name); };
const p1 = changePayload(repo, { planeItem: ITEM });
const r1 = await runAsync('change', p1);
dropWorktree(repo, r1.result);
same(r1.result.outcome, 'completed', 'a run with a planeItem');
// the real record step returns what merge-gate reads to release Plane: head, baseSha and the declared list
const wcr = script.journal['write-change-record'];
same(wcr.binding, '', 'no intent means no reusable check-in');
if (!/^[a-f0-9]{64}$/.test(wcr.spotlightSha)) fail('the no-intent packet still needs a journal digest');
same([wcr.ok, typeof wcr.head, typeof wcr.baseSha, wcr.liveRequirements], [true, 'string', 'string', []], 'the record step returns head, baseSha and liveRequirements');
same(planeCalls(), [IN_PROGRESS], 'plane-item moved the item once with the exact arguments');
same(planeCallsWhenBuilding, [IN_PROGRESS], 'the item moved before the builder started');
same(planeRows(p1.name, 'plane-guard').map((x) => x.outcome), ['ok'], 'the claim is logged');
same(planeItemOf(ITEM).state, 'In Progress', 'a completed run leaves the item In Progress');
const texts = planeTexts(ITEM);
if (!/event=started/.test(texts[0]) || !/event=ended outcome=completed/.test(texts[texts.length - 1])) fail(`the run is not bracketed by its markers: ${JSON.stringify(texts)}`);
if (!texts.some((t) => t.includes('building on branch'))) fail(`no build-started comment: ${JSON.stringify(texts)}`);

// change: with slices, still one move, before any slice builder starts
const ITEM2 = 'WORK-13';
let seenAtSlice = null;
script.reply = (name) => { if (name.startsWith('implement-slice-') && seenAtSlice === null) seenAtSlice = planeCalls().length; return passReply(name); };
const p2 = changePayload(repo, { planeItem: ITEM2, slices: [{ name: 'a', goal: 'ga' }, { name: 'b', goal: 'gb' }] });
const r2 = await runAsync('change', p2);
dropWorktree(repo, r2.result);
same(planeCalls().length, 2, 'a sliced run moves its item once');
same(seenAtSlice, 2, 'the item moved before the first slice builder');
script.reply = passReply;

// change: Plane that will not move the item, or cannot be read, fails closed at the start: plane-failed before any agent starts, nothing to roll back, the run's marker ended
for (const [what, apply, undo, detail] of [
  ['a plane-item that cannot move the item', () => setPlaneMode('fail'), () => setPlaneMode('ok'), 'unreachable'],
  ['a plane-item that is down', () => setPlaneMode('down'), () => setPlaneMode('ok'), 'unreachable'],
  ['a missing plane-item', () => { process.env.CHANGE_PLANE_ITEM_BIN = '/nonexistent/plane-item'; }, () => { process.env.CHANGE_PLANE_ITEM_BIN = planeBin; }, 'unreachable'],
]) {
  const item = 'WORK-2' + Math.floor(Math.random() * 1e6);
  apply();
  const p = changePayload(repo, { planeItem: item });
  const r = await runAsync('change', p);
  undo();
  same(r.result.outcome, 'plane-failed', `${what} stops the run`);
  same([r.result.worktreePath, r.calls.length], ['', 0], `${what}: no worktree, no agent`);
  if (!r.result.summary.includes(item) || !r.result.summary.includes(detail)) fail(`${what}: the summary does not name the item and the reason: ${r.result.summary}`);
  same(planeRows(p.name, 'plane-guard').map((x) => x.outcome), [detail], `${what} is logged`);
  const later = planeItemOf(item);
  if (later.state !== 'Todo') fail(`${what}: the item was left ${later.state}`);
  if (later.comments.length && !/event=ended/.test(later.comments[later.comments.length - 1].text)) fail(`${what}: a started marker was left open: ${JSON.stringify(later.comments)}`);
  if (!logRows().some((x) => x.run === p.name && x.stage === 'end' && x.outcome === 'plane-failed')) fail(`${what}: no end row`);
}

// change: plane-item runs without blocking the event loop
const held = heldCommand('slow-plane', '');   // up, then waits to be let go: the event loop must turn meanwhile (a blocked one never reaches the release: the hang guard fails the test)
process.env.CHANGE_PLANE_ITEM_BIN = held.bin;
const p3 = changePayload(repo, {});
const pending3 = runAsync('change', p3);
await held.running();
await loopTurns(20);
held.release();
const r3 = await pending3;
process.env.CHANGE_PLANE_ITEM_BIN = planeBin;
same(r3.result.outcome, 'plane-failed', 'a plane-item that answers nothing');

// change: a run that suspends on an agent or an ask is NOT ended. T3 suspends by interrupting the fiber, which runs `Effect.ensuring` finalizers, so cleanup there fires on every suspend (it once put
// an item back to Todo 247 ms after plane-guard, when explore-and-plan suspended). The cleanup is `onEnd`, which T3 calls only for a real cancel.
{
  // the state file is keyed by T3's run id (change-runs/<run id>.json)
  const claimFile = (runId) => path.join(tmpState, 'agent-ops', 'change-runs', `${runId}.json`);
  const stateOf = (runId) => (fs.existsSync(claimFile(runId)) ? JSON.parse(fs.readFileSync(claimFile(runId), 'utf8')) : null);
  const endNotices = (name, from) => sends().slice(from).filter((n) => n.stdin.includes(`[change · ${name}] ended:`));
  const planeRowsOf = (name) => logRows().filter((x) => x.run === name && x.workflow === 'change' && ['plane-run-end', 'plane-rollback', 'plane-end'].includes(x.stage));
  const suspendedAt = async (what, extra, { step = false } = {}) => {
    const p = changePayload(repo, extra);
    const sentBefore = sends().length;
    const stepsBefore = stepNames.length;
    if (step) script.suspendStepAt = (n) => n === what; else script.suspendAt = (n) => n === what;
    let out;
    try {
      out = await runUntilSuspended('change', p);
    } finally {
      script.suspendAt = null;
      script.suspendStepAt = null;
    }
    same(out.suspended, true, `the run suspends at ${what}`);
    return { p, sentBefore, stepsBefore, runId: out.runId };
  };
  // (a) suspended on an agent: the item stays In Progress, nothing says the run ended, the claim is still on file for onEnd
  const sa = await suspendedAt('explore-and-plan', { name: 'pl-suspend-agent', planeItem: 'WORK-94' });
  same(planeItemOf('WORK-94').state, 'In Progress', 'a run suspended on an agent keeps its item In Progress');
  same(stepNames.slice(sa.stepsBefore).filter((n) => n === 'plane-close' || n === 'notify-run-end'), [], 'a suspend closes no claim and notifies no end');
  same(endNotices(sa.p.name, sa.sentBefore).length, 0, 'a suspend tells the Coordinator nothing about an end');
  if (planeTexts('WORK-94').some((t) => /event=ended/.test(t))) fail(`a suspended run posted its ended marker: ${JSON.stringify(planeTexts('WORK-94'))}`);
  same(planeRowsOf(sa.p.name), [], 'a suspend writes no plane-run-end or rollback row');
  if (stateOf(sa.runId)?.claim?.key !== 'WORK-94') fail(`the run state file for onEnd does not hold the claim after plane-start: ${JSON.stringify(stateOf(sa.runId))}`);
  // a run that fails `held` on the same name must not touch the live run's state file (its own file is another id's, and it removes that one at its end)
  const held2 = await runAsync('change', { ...sa.p, name: sa.p.name });
  same(held2.result.outcome, 'plane-failed', 'a second run on the same held item fails held');
  if (stateOf(sa.runId)?.claim?.key !== 'WORK-94') fail(`a second start that failed held changed the live run's state file: ${JSON.stringify(stateOf(sa.runId))}`);
  if (stateOf(held2.runId) !== null) fail('a run that ended on its own left its state file behind');

  // (b) true cancellation: onEnd is called once, outside any run context, and does the whole cleanup
  const sentBeforeEnd = sends().length;
  await endOfRun('change', sa.p, 'cancelled', sa.runId);
  same(planeItemOf('WORK-94').state, 'Todo', 'a cancelled run rolls its Plane item back to Todo');
  if (!planeTexts('WORK-94').some((t) => /event=ended outcome=cancelled/.test(t))) fail(`a cancelled run did not post its ended marker: ${JSON.stringify(planeTexts('WORK-94'))}`);
  same(planeRowsOf(sa.p.name).map((x) => [x.stage, x.outcome]), [['plane-run-end', 'cancelled'], ['plane-rollback', 'moved']], 'a cancel writes plane-run-end and the rollback row');
  const cancelNotices = endNotices(sa.p.name, sentBeforeEnd);
  same(cancelNotices.length, 1, 'a cancelled run tells the Coordinator thread exactly once');
  same(cancelNotices[0].args, ['thread', 'send', 'coord-thread', '-'], 'the cancel notice goes to the Coordinator thread');
  if (!cancelNotices[0].stdin.includes('ended: cancelled.')) fail(`the cancel notice does not say cancelled: ${cancelNotices[0].stdin}`);
  if (stateOf(sa.runId) !== null) fail('the state file is still there after the cancel closed the claim');
  if (stepNames.slice(sa.stepsBefore).includes('onEnd')) fail('onEnd must not run a journaled step of its own');
  // a second onEnd finds no claim: Plane is not touched again (the notice is T3's to send once: it runs onEnd once)
  const callsBefore2 = planeCalls().length;
  const allBefore2 = planeAll().length;
  const rowsBefore2 = logRows().length;
  const sentBefore2 = sends().length;
  await endOfRun('change', sa.p, 'cancelled', sa.runId);
  same([planeCalls().length, planeAll().length, logRows().length, sends().length], [callsBefore2, allBefore2, rowsBefore2, sentBefore2], 'a repeat onEnd finds no state file: no Plane call, no log row, no notice');

  // (c) the ends T3 reports on its own (completed, stopped, skipped) are not cancels: onEnd does nothing
  const sc = await suspendedAt('explore-and-plan', { name: 'pl-suspend-noop', planeItem: 'WORK-95' });
  const sentBeforeNoop = sends().length;
  for (const outcome of ['completed', 'stopped', 'skipped']) await endOfRun('change', sc.p, outcome, sc.runId);
  same([planeItemOf('WORK-95').state, endNotices(sc.p.name, sentBeforeNoop).length], ['In Progress', 0], 'onEnd only acts on a cancel');
  if (stateOf(sc.runId)?.claim?.key !== 'WORK-95') fail('a non-cancel end touched the run state file');
  await endOfRun('change', sc.p, 'cancelled', sc.runId);

  // (d) suspended on an ask (the shared bar asks the owner to approve the intent): the same, nothing ended
  const sd = await suspendedAt('approve-plan', { name: 'pl-suspend-ask', planeItem: 'WORK-96', bar: 'shared', ownerIntent: 'Owner Intent: do the thing.' });
  same(planeItemOf('WORK-96').state, 'In Progress', 'a run suspended on an ask keeps its item In Progress');
  same(stepNames.slice(sd.stepsBefore).filter((n) => n === 'plane-close' || n === 'notify-run-end'), [], 'a suspend on an ask closes no claim and notifies no end');
  same(endNotices(sd.p.name, sd.sentBefore).length, 0, 'a suspend on an ask tells the Coordinator nothing about an end');
  await endOfRun('change', sd.p, 'cancelled', sd.runId);
  same([planeItemOf('WORK-96').state, endNotices(sd.p.name, sd.sentBefore).length], ['Todo', 1], 'a cancel while suspended on an ask rolls back and notifies once');

  // (e) a run that ends on its own closes its claim itself (plane-close) and removes the claim file, so a later onEnd has nothing to close
  const pe = changePayload(repo, { name: 'pl-ends', planeItem: 'WORK-97' });
  script.reply = (name) => (name === 'explore-and-plan' ? 'VERDICT: FAIL\nno' : passReply(name));
  const re = await runAsync('change', pe);
  script.reply = passReply;
  dropWorktree(repo, re.result);
  if (stateOf(re.runId) !== null) fail(`the state file outlived finish (${re.result.outcome})`);
  // an onEnd for it finds no state file: nothing at all happens
  const quiet = { calls: planeAll().length, rows: logRows().length, sent: sends().length };
  await endOfRun('change', pe, 'cancelled', re.runId);
  same({ calls: planeAll().length, rows: logRows().length, sent: sends().length }, quiet, 'an onEnd after the run finished is a silent no-op');

  // (f) an end id T3 knows from some other run (the 22 historical cancelled runs T3's sweep calls onEnd for): no state file, so 0 notices, 0 Plane calls, 0 log rows
  const unknownBefore = { calls: planeAll().length, writes: planeCalls().length, rows: logRows().length, sent: sends().length };
  await endOfRun('change', changePayload(repo, { name: 'pl-historical', planeItem: 'WORK-94', notifyThreadId: 'thread-hist' }));
  same({ calls: planeAll().length, writes: planeCalls().length, rows: logRows().length, sent: sends().length }, unknownBefore, 'an onEnd for an unknown run id is a silent no-op');

  // (g) a second run with the same name and item, cancelled before plane-start, leaves the live run's claim alone
  const live = await suspendedAt('explore-and-plan', { name: 'pl-same-name', planeItem: 'WORK-98' });
  const second = await suspendedAt('plane-start', { name: 'pl-same-name', planeItem: 'WORK-98' }, { step: true });
  same(stateOf(second.runId), { claim: null }, 'a run stopped before plane-start has a state file with no claim');
  const beforeG = { texts: planeTexts('WORK-98'), calls: planeCalls().length };
  await endOfRun('change', second.p, 'cancelled', second.runId);
  same({ texts: planeTexts('WORK-98'), calls: planeCalls().length }, beforeG, 'cancelling the second run touched nothing on the item');
  same(planeItemOf('WORK-98').state, 'In Progress', 'the live run keeps its item In Progress');
  if (stateOf(live.runId)?.claim?.key !== 'WORK-98') fail(`the live run's state file was changed: ${JSON.stringify(stateOf(live.runId))}`);
  if (stateOf(second.runId) !== null) fail('the cancelled second run left its state file');
  same(endNotices('pl-same-name', second.sentBefore).length, 1, 'the second run, cancelled, tells the Coordinator once');
  // the live run is still cancellable and rolls back
  await endOfRun('change', live.p, 'cancelled', live.runId);
  same(planeItemOf('WORK-98').state, 'Todo', 'the live run, cancelled later, rolls its item back');

  // (h) run A holds the item, run B reclaims it (planeReclaim, same name), then A is cancelled: A must not roll the item back or post `ended` for B
  const ra = await suspendedAt('explore-and-plan', { name: 'pl-reclaim', planeItem: 'WORK-99' });
  const rb = await suspendedAt('explore-and-plan', { name: 'pl-reclaim', planeItem: 'WORK-99', planeReclaim: true });
  same(planeItemOf('WORK-99').state, 'In Progress', 'run B holds the reclaimed item In Progress');
  const bClaim = stateOf(rb.runId);
  if (!bClaim?.claim || bClaim.claim.key !== 'WORK-99') fail(`run B has no claim on file: ${JSON.stringify(bClaim)}`);
  const aClaimRunId = stateOf(ra.runId).claim.runId;
  const beforeH = { texts: planeTexts('WORK-99'), moves: planeCalls().filter((c) => c.startsWith('transition|WORK-99')).length, sent: sends().length };
  await endOfRun('change', ra.p, 'cancelled', ra.runId);
  same(planeItemOf('WORK-99').state, 'In Progress', 'cancelling the reclaimed run A leaves the item In Progress');
  same(planeTexts('WORK-99'), beforeH.texts, 'cancelling the reclaimed run A posts nothing on the item (no rollback comment, no ended marker)');
  same(planeCalls().filter((c) => c.startsWith('transition|WORK-99')).length, beforeH.moves, 'cancelling the reclaimed run A moves nothing');
  same(planeRowsOf(ra.p.name).filter((x) => x.run_id === aClaimRunId).map((x) => [x.stage, x.outcome]), [['plane-run-end', 'cancelled'], ['plane-rollback', 'skipped']], 'run A logs that its rollback was skipped');
  same(endNotices(ra.p.name, beforeH.sent).length, 1, 'run A still tells the Coordinator it was cancelled, once');
  if (stateOf(ra.runId) !== null) fail('run A left its state file');
  same(stateOf(rb.runId), bClaim, "run B's state file is intact");
  // B is still a working run: cancelled, it rolls back
  await endOfRun('change', rb.p, 'cancelled', rb.runId);
  same(planeItemOf('WORK-99').state, 'Todo', 'run B, cancelled later, rolls the item back');
  if (!planeTexts('WORK-99').some((t) => new RegExp(`id=${stateOf(rb.runId)?.claim?.runId ?? bClaim.claim.runId} event=ended outcome=cancelled`).test(t))) fail(`run B did not post its own ended marker: ${JSON.stringify(planeTexts('WORK-99'))}`);
}

// merge-gate: the stand-in gh reads the PR as open and mergeable; the stand-in records merges and how many plane calls had happened when each ran
const PR = 'https://github.com/cartwmic/scratch/pull/9';
const SPR = 'https://github.com/cartwmic/dotfiles/pull/9';
const doneRows = () => logRows().filter((r) => r.workflow === 'merge-gate' && r.prUrl === PR && r.action === 'plane-done');
const gate = async (extra) => { clearMerges(); asks.length = 0; const { bar, ...ex } = extra || {}; const gateRepo = newRepo(); if (bar === 'shared') setBar(gateRepo, 'shared'); return (await runAsync('merge-gate', { project: '/tmp', projectPath: gateRepo, prUrl: bar === 'shared' ? SPR : PR, changeRecord: writeRecord(), ...ex })).result; };
const DONE = 'transition|WORK-12|--state|Done';

// no planeItem in the payload: the change record's key finishes the merge
let n = planeCalls().length;
same(await gate({}), { merged: true, outcome: 'merged', prUrl: PR }, 'merge with the record\'s planeItem');
same(planeCalls().slice(n), [DONE], 'the record\'s key moved to Done');

// planeItem: merged, then the item moves to Done, once, with the exact arguments
n = planeCalls().length;
same(await gate({ planeItem: ITEM }), { merged: true, outcome: 'merged', prUrl: PR }, 'merge with a planeItem');
same(planeCalls().slice(n), [DONE], 'the item moved to Done');
same(ghPosts('merge').map((x) => ['merge', x.planeCalls]), [['merge', n]], 'the merge ran first: no plane call had happened when it did');
same(doneRows().slice(1).map((r) => r.outcome), ['moved'], 'the move is logged');

// Plane down after the merge: it is retried once, then the merge result says so (merged-plane-failed): never silent, never un-merged
for (const [what, apply, undo, calls] of [
  ['a failing plane-item', () => setPlaneMode('fail'), () => setPlaneMode('ok'), 2],
  ['a missing plane-item', () => { process.env.MERGE_GATE_PLANE_ITEM_BIN = '/nonexistent/plane-item'; }, () => { process.env.MERGE_GATE_PLANE_ITEM_BIN = planeBin; }, 0],
]) {
  apply();
  const rowsBefore = doneRows().length;
  const callsBefore = planeCalls().length;
  const out = await gate({ planeItem: ITEM });
  undo();
  same(out, { merged: true, outcome: 'merged-plane-failed', prUrl: PR }, `${what} is reported, not hidden`);
  same(mergeList().length, 1, `${what}: the merge still happened once`);
  same(doneRows().slice(rowsBefore).map((r) => r.outcome), ['retrying', 'failed'], `${what} is retried once and logged`);
  same(planeCalls().length - callsBefore, calls, `${what}: calls made`);
}
// the first attempt fails and the retry works: merged, with both attempts logged
setPlaneMode('fail');
let flips = 0;
const flaky = fakeBin('flaky-plane', `echo "$1|$2|$3|$4" >> '${planeCallsFile}'\nif [ -f '${tmpRoot}/flaky-once' ]; then exit 0; fi\ntouch '${tmpRoot}/flaky-once'\nexit 1`);
process.env.MERGE_GATE_PLANE_ITEM_BIN = flaky;
const rowsB = doneRows().length;
same(await gate({ planeItem: ITEM }), { merged: true, outcome: 'merged', prUrl: PR }, 'a retry that works');
same(doneRows().slice(rowsB).map((r) => r.outcome), ['retrying', 'moved'], 'both attempts logged');
process.env.MERGE_GATE_PLANE_ITEM_BIN = planeBin;
setPlaneMode('ok');

// nothing merged, nothing moved: checks failing, a PR that is not mergeable, the owner holding it
n = planeCalls().length;
setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } });
same((await gate({ planeItem: ITEM })).merged, false, 'failing checks');
setGh({ pr: { statusCheckRollup: [CLEAN_CI, FULL_TESTS, FULL_BUDGET] } });
script.answer = () => 'hold';
same((await gate({ planeItem: ITEM, bar: 'shared' })).outcome, 'held:hold', 'the owner held the merge');
same(mergeList(), [], 'nothing was merged');
same(planeCalls().length, n, 'plane-item was not called when nothing merged');
// the real chain: a completed `change` run writes its record, and the unmodified merge-gate reads that record and its journal. An empty list moves Plane to Done; a non-empty list keeps the item In Progress as live-pending
script.answer = () => 'approve';
for (const [liveRequirements, prNumber, outcome] of [[[], 42, 'moved'], [['x'], 43, 'live-pending']]) {
  const p = changePayload(repo, { liveRequirements });
  setIntentMode('pass');
  const r = await runAsync('change', p);
  dropWorktree(repo, r.result);
  same(r.result.outcome, 'completed', `a real change run with liveRequirements ${JSON.stringify(liveRequirements)} completes`);
  const recFile = path.join(tmpState, 'agent-ops', 'change-records', `${p.name}.json`);
  const rec = JSON.parse(fs.readFileSync(recFile, 'utf8'));
  const url = `https://github.com/cartwmic/scratch/pull/${prNumber}`;
  setGh({ mergeCommit: squashCommit(rec.baseSha, execFileSync('git', ['-C', repo, 'rev-parse', rec.head + '^{tree}'], { encoding: 'utf8' }).trim()), pr: { headRefOid: rec.head, baseRefOid: rec.baseSha, body: `Plane: ${p.planeItem}\n` } });
  clearMerges();
  const before = planeCalls().length;
  const out = (await runAsync('merge-gate', { project: '/tmp', projectPath: repo, prUrl: url, changeRecord: recFile })).result;
  same([out.merged, out.outcome], [true, 'merged'], `liveRequirements ${JSON.stringify(liveRequirements)}: the real record merges`);
  same(logRows().filter((x) => x.workflow === 'merge-gate' && x.prUrl === url && x.action === 'plane-done').map((x) => x.outcome), [outcome], `liveRequirements ${JSON.stringify(liveRequirements)}: the plane-done row`);
  same(planeCalls().slice(before).filter((c) => c === `transition|${p.planeItem}|--state|Done`).length, outcome === 'moved' ? 1 : 0, `liveRequirements ${JSON.stringify(liveRequirements)}: Plane moved to Done only for an empty list`);
  same(planeItemOf(p.planeItem).state, outcome === 'moved' ? 'Done' : 'In Progress', `liveRequirements ${JSON.stringify(liveRequirements)}: the item's state`);
}
console.log(JSON.stringify({ ok: true }));
});
"""


# The intent-review page (plan-page-readability): unit cases for the pure helpers, and the outside-in change runs that write it.
CHANGE_PAGE_UNIT = r"""
runScenario(async () => {
const home = '/custom/root';
const strip = (t) => changeMod.stripLocalLinks(t, home);
// stripLocalLinks: each local form becomes its plain label; http(s), images, relative links and code fences are untouched
same(strip('[change.ts](file:///home/u/repo/change.ts#L10-L20)'), 'change.ts', 'file:// link');
same(strip('[a](/home/u/a.ts)'), 'a', 'a /home path');
same(strip('[b](/Users/u/b.ts)'), 'b', 'a /Users path');
same(strip('[c](~/c.ts)'), 'c', 'a ~/ path');
same(strip('[d]($HOME/d.ts)'), 'd', 'a $HOME path');
same(strip('[e](${HOME}/e.ts)'), 'e', 'a ${HOME} path');
same(strip('[f](/custom/root/f.ts)'), 'f', 'the given home folder');
same(strip('[`:10-20`](file:///home/u/a.ts#L10-L20)'), '`:10-20`', 'a backticked label keeps its code marks');
same(strip('[g](file:///home/u/g.ts "t")'), 'g', 'a link with a title');
same(strip('<file:///home/u/h.ts>'), '/home/u/h.ts', 'a file autolink becomes its path');
same(strip('[audit](https://shartifacts.internal.cartwmic.com/view/abc)'), '[audit](https://shartifacts.internal.cartwmic.com/view/abc)', 'an https link is kept');
same(strip('[site](http://example.com)'), '[site](http://example.com)', 'an http link is kept');
same(strip('![img](/home/u/img.png)'), '![img](/home/u/img.png)', 'an image is kept');
same(strip('[rel](docs/x.md)'), '[rel](docs/x.md)', 'a relative link is kept');
same(strip('```\n[x](/home/u/x.ts)\n```'), '```\n[x](/home/u/x.ts)\n```', 'a backtick fence is kept');
same(strip('~~~\n[y](file:///home/u/y.ts)\n~~~'), '~~~\n[y](file:///home/u/y.ts)\n~~~', 'a tilde fence is kept');

// checkPlanSummary: the four labels, each with text
const ok = (text) => changeMod.checkPlanSummary(text);
const std = '## Summary\n\n- **What changes:** a.\n- **What you decide:** b.\n- **Recommendation:** approve.\n- **Risks:** low.';
same([ok(std).ok, ok(std).missing], [true, []], 'the standard format passes');
const mock = '## Summary\n\n- **What changes.** a.\n- **You are deciding.** b.\n- **Recommendation: approve.** Both reviewers passed the plan.\n- **Risks.**\n  - low, and tested.\n';
same([ok(mock).ok, ok(mock).missing], [true, []], 'the approved mock format passes (bold closing after the value, sub-bullets)');
const h1 = '# Summary\n\n- **What changes:** a.\n- **What you decide:** b.\n- **Recommendation:** approve.\n- **Risks:** low.\n\n## 1. Goal\n\nTHE-GOAL-SENTINEL';
same(ok(h1).ok, true, 'a # Summary with a ## section after it passes');
if (ok(h1).section.includes('1. Goal') || ok(h1).section.includes('THE-GOAL-SENTINEL')) fail('a # Summary swallowed the ## 1. Goal section');
same(ok('# Plan\n\n## 1. Goal\n\nx').missing, ['## Summary section'], 'a plan without a Summary heading is missing it');
for (const label of ['What changes', 'What you decide', 'Recommendation', 'Risks']) {
  const lines = std.split('\n').filter((l) => !l.includes(`**${label}`));
  same(ok(lines.join('\n')).missing, [label], `a plan missing ${label} names it`);
}
same(ok('## Summary\n\n- **Risks:**\n- **Recommendation:** approve\n- **What changes:** a\n- **What you decide:** b').missing, ['Risks'], 'a label with no text is missing (the next bullet is not its text)');
same(ok('## Summary\n\n- **What changes:** a\n- **What you decide:** b\n- **Recommendation:** approve\n- **Risks:**').missing, ['Risks'], 'a label with no text at the end is missing');
same(ok('## Summary\n\n- **What changes:** a\n- **What you decide:** b\n- **Recommendation:** approve\nRisks are low').missing, ['Risks'], 'prose without a label is not a Risks label');
same(ok('~~~\n## Summary\n- **What changes:** a\n- **What you decide:** b\n- **Recommendation:** approve\n- **Risks:** low\n~~~').missing, ['## Summary section'], 'a Summary heading inside a code fence does not count');

// renderIntentReview: the page from recorded inputs
const PLAN = [
  '# Plan: demo', '',
  '## Summary', '',
  '- **What changes:** the page, see [repo file](file:///home/u/repo/change.ts#L1).',
  '- **What you decide:** approve.',
  '- **Recommendation:** approve. Read [the audit](https://shartifacts.internal.cartwmic.com/view/abc).',
  '- **Risks:** low.', '',
  '## 1. Goal', '', 'Do the thing, see [a](/home/u/a.ts).', '',
  '## 6. Design Principles Table (§1–§16)', '', 'DP-INTRO-SENTINEL see [x](~/x.md).', '',
  '| # | Principle | Answer |', '|---|---|---|',
  '| 1 | Composable | ROW-ONE-SENTINEL [y](file:///home/u/y.ts) |',
  '| 2 | Kernel | ROW-TWO-SENTINEL |', '',
  'DP-OUTRO-SENTINEL.', '',
  '## 7. Next', '', 'PLAN-TAIL-SENTINEL',
].join('\n');
const INTENT = 'OWNER-INTENT-SENTINEL the owner text, see [o](file:///home/u/o.md)';
const rounds = [
  { label: 'round 0', agentCheck: 'passed', replies: [{ name: 'opus', verdict: 'pass', text: 'OPUS-FINDINGS-SENTINEL one' }, { name: 'neon', verdict: 'fail', text: 'NEON-FINDINGS-SENTINEL two' }] },
  { label: 'round 1 (revised plan)', agentCheck: 'passed', replies: [{ name: 'opus', verdict: 'pass', text: 'OPUS-R1-SENTINEL' }, { name: 'neon', verdict: 'pass', text: 'NEON-R1-SENTINEL' }] },
];
const input = (over = {}) => ({ name: 'demo-run', goal: 'GOAL-SENTINEL the goal', barLine: 'Bar: cartwmic/dotfiles = shared', ownerIntent: INTENT, ownerIntentLabel: 'owner-supplied, not vouched', ownerIntentSha: 'c'.repeat(64), vouchFile: '/home/u/vouch.md', planText: PLAN, blockers: [], gateHistory: ['Revise round 1 ran because: neon: did not pass the plan', 'HISTORY-SENTINEL-2'], rounds, ...over });
const page = changeMod.renderIntentReview(input());
const md = page.markdown;
const count = (s, sub) => s.split(sub).length - 1;
same([page.summaryPresent, page.collapsedBlocks], [true, 6], 'two rounds and a table: six collapsed blocks');
if (!md.startsWith('# Intent review: demo-run\n')) fail('the page does not open with its title');
const at = (s) => md.indexOf(s);
if (!(at('**Ready for your decision**') > 0 && at('**Ready for your decision**') < at('## Summary') && at('## Summary') < at('## Read more') && at('## Read more') < at('<details>'))) fail('the order is not status line, Summary, Read more, details');
if (!(page.topScreenChars > 0 && page.topScreenChars < 2000)) fail(`the top screen is ${page.topScreenChars} characters`);
const top = md.slice(0, page.topScreenChars);
for (const want of ['reviewers: opus PASS, neon PASS', 'agent-check intent: passed', 'blockers: none', 'bar: cartwmic/dotfiles = shared', '- **What changes:**', 'Risks:']) if (!top.includes(want)) fail(`the top screen lacks ${want}`);
if (top.includes('## 1. Goal') || top.includes('DP-INTRO') || top.includes('OWNER-INTENT-SENTINEL')) fail('the top screen carries detail');
const facts = ['demo-run', 'GOAL-SENTINEL', 'Bar: cartwmic/dotfiles = shared', 'c'.repeat(64), '/home/u/vouch.md', 'HISTORY-SENTINEL-2', 'Revise round 1 ran because: neon: did not pass the plan', 'OWNER-INTENT-SENTINEL', '## 1. Goal', 'DP-INTRO-SENTINEL', 'ROW-ONE-SENTINEL', 'ROW-TWO-SENTINEL', 'DP-OUTRO-SENTINEL', 'PLAN-TAIL-SENTINEL', 'round 0', 'round 1 (revised plan)', 'agent-check intent: passed', 'OPUS-FINDINGS-SENTINEL one', 'NEON-FINDINGS-SENTINEL two', 'OPUS-R1-SENTINEL', 'NEON-R1-SENTINEL', '### neon: FAIL', '### opus: PASS', 'owner-supplied, not vouched', '(2 rows)', 'vouched at sign-off'];
const missing = facts.filter((f) => !md.includes(f));
same(missing, [], 'every input fact is in the page');
same(count(md, 'OWNER-INTENT-SENTINEL'), 1, 'the owner intent is shown once');
same(count(md, '<summary>'), 6, 'the six summaries are collapsible blocks');
const planLinks = md.split(INTENT).join('').match(/\]\((file:|\/home\/|~\/)/g);
if (planLinks) fail(`a local link survived in the plan: ${planLinks}`);
if (!md.includes('[the audit](https://shartifacts.internal.cartwmic.com/view/abc)') || !md.includes('[o](file:///home/u/o.md)')) fail('an https link was changed, or the owner intent was passed through the link strip');
if (!md.includes('the page, see repo file')) fail('a local link in the summary was not made plain');
same(page.longestLine, Math.max(...md.split('\n').map((l) => l.length)), 'the longest line is measured');
// the Summary is never a list of details: the summary's own lines are the four labels, and the plan in full holds the rest
const withoutDp = changeMod.renderIntentReview(input({ rounds: rounds.slice(0, 1) }));
same(withoutDp.collapsedBlocks, 5, 'one round and a table: five collapsed blocks');
const noTable = changeMod.renderIntentReview(input({ planText: '## Summary\n\n- **What changes:** a\n- **What you decide:** b\n- **Recommendation:** approve\n- **Risks:** low\n\n## 1. Goal\n\nx', rounds: rounds.slice(0, 1) }));
same(noTable.collapsedBlocks, 4, 'one round and no table: four collapsed blocks');
const blocked = changeMod.renderIntentReview(input({ blockers: ['neon: did not pass the plan', 'plan summary missing required part(s): Risks'] }));
if (!blocked.markdown.includes('**Blocked (2 blockers left)**') || !blocked.markdown.includes('> **Blockers:** neon: did not pass the plan; plan summary missing required part(s): Risks')) fail('blockers are not on the status line and callout');
// the goal is the owner intent: shown once, as a pointer
const notRunPersonal = changeMod.renderIntentReview(input({ barLine: 'Bar: cartwmic/x = personal', rounds: [{ ...rounds[1], agentCheck: 'error' }] })).markdown;
same(notRunPersonal.split('\n').find((l) => l.startsWith('**Ready for your decision')), '**Ready for your decision (the intent check did not run)** · reviewers: opus PASS, neon PASS · the intent check did not run · bar: cartwmic/x = personal', 'personal: a check that did not run is ready, and says so, with no blockers segment');
const notRunShared = changeMod.renderIntentReview(input({ blockers: ['the intent check did not run'], rounds: [{ ...rounds[1], agentCheck: 'error' }] })).markdown;
same(notRunShared.split('\n').find((l) => l.startsWith('**Blocked')), '**Blocked (1 blocker left)** · reviewers: opus PASS, neon PASS · the intent check did not run · blockers: 1 · bar: cartwmic/dotfiles = shared', 'shared: the blocked line counts the not-run blocker');
if (notRunPersonal.includes('blockers: none') || notRunShared.includes('blockers: none')) fail('a check that did not run shows blockers: none');
const same1 = changeMod.renderIntentReview(input({ goal: INTENT }));
same(count(same1.markdown, 'OWNER-INTENT-SENTINEL'), 1, 'a goal equal to the owner intent does not repeat it');
if (!same1.markdown.includes('(same as Owner intent as given above)')) fail('the goal is not shown as a pointer to the owner intent');
const embed = changeMod.renderIntentReview(input({ goal: `Ship it. ${INTENT} Thanks.` }));
same(count(embed.markdown, 'OWNER-INTENT-SENTINEL'), 1, 'a goal that embeds the owner intent does not repeat it');
// no owner intent: no hash is invented, no goal is corrupted
const none = changeMod.renderIntentReview(input({ ownerIntent: '', ownerIntentLabel: '', ownerIntentSha: '', vouchFile: '', goal: 'GOAL-ONLY' }));
same([none.markdown.includes('Owner intent sha256: (none)'), none.markdown.includes('(no Owner Intent given)'), none.markdown.includes('**Goal as handed to the planner:**\n\nGOAL-ONLY')], [true, true, true], 'no owner intent: sha (none), the owner block says so, and the goal is kept whole');
// an inline run with the intent but no sha in the record: the sha is computed the way change.ts does
const inline = changeMod.renderIntentReview(input({ ownerIntentSha: '' }));
if (!inline.markdown.includes(`Owner intent sha256: ${sha256(INTENT)}`)) fail('an inline intent did not get its sha256 in the record');
// no summary: the page says so and invents none
const bare = changeMod.renderIntentReview(input({ planText: '## 1. Goal\n\nPLAIN-PLAN-SENTINEL' }));
same([bare.summaryPresent, bare.markdown.includes('_No valid four-label summary was provided by the planner (missing: ## Summary section)._'), bare.markdown.includes('- **What changes:**')], [false, true, false], 'a plan without a summary is said so, and no summary is invented');
if (!bare.markdown.includes('PLAIN-PLAN-SENTINEL')) fail('a plan without a summary lost its text');
console.log(JSON.stringify({ ok: true }));
});
"""

# The outside-in change runs (the real workflow with scripted planner replies): a missing summary is a blocker the planner revises; a plan still without one stops at the owner gate.
CHANGE_PAGE_FLOW = CHANGE_COMMON + r"""
const SUMMARY_NO_RISKS = '## Summary\n\n- **What changes:** the change.\n- **What you decide:** approve.\n- **Recommendation:** approve.\n\n## Details\n\nPLAN-NO-RISKS-V1';
runScenario(async () => {
// 1. a planner that leaves out Risks is sent back once; the revise carries the summary and the run completes
scripted({ 'explore-and-plan': SUMMARY_NO_RISKS, 'revise-plan-r1': validPlan('PLAN-FIXED-R1') });
let p = changePayload(repo, { ownerIntent: 'OWNER-PAGE-SENTINEL' });
let r = await done(p);
same(r.result.outcome, 'completed', 'a plan revised to carry its summary completes');
const revBrief = r.calls.find((c) => c.name === 'revise-plan-r1').opts.brief;
if (!revBrief.includes('plan summary missing required part(s): Risks') || !revBrief.includes('Open your plan with a `## Summary` section')) fail('the revise brief lacks the summary blocker or the summary rule');
let art = logRows().find((x) => x.run === p.name && x.stage === 'plan-artifact');
same([art.summary_present, art.collapsed_blocks > 0, art.top_screen_chars > 0, art.page_chars > 0, art.longest_line > 0], [true, true, true, true, true], 'the plan-artifact row logs the page measures');
// 2. a planner that never adds Risks: the owner gate holds the run, and the page says the summary is missing
scripted({ 'explore-and-plan': SUMMARY_NO_RISKS, 'revise-plan-*': (n) => SUMMARY_NO_RISKS.replace('PLAN-NO-RISKS-V1', `PLAN-NO-RISKS-${n}`) });
script.answer = () => 'stop';
p = changePayload(repo, { ownerIntent: 'OWNER-PAGE-SENTINEL' });
r = await done(p);
if (names(r.calls).includes('implement')) fail('a plan without its summary reached the builder');
const gate = logRows().find((x) => x.run === p.name && x.stage === 'plan-gate' && String(x.outcome).startsWith('failed:'));
same(gate && gate.summary_missing, true, 'the plan-gate stop logs summary_missing');
art = logRows().find((x) => x.run === p.name && x.stage === 'plan-artifact');
same(art.summary_present, false, 'the page logs that the summary is missing');
const page = fs.readFileSync(artifactOf(p.name), 'utf8');
if (!page.includes('_No valid four-label summary was provided by the planner (missing: Risks)._') || page.includes('- **Risks:**')) fail('the page invented a summary or hid the gap');
console.log(JSON.stringify({ ok: true }));
});
"""


# #1580: a `change` run can adopt an existing branch. These scenarios run the real workflow on real git repos: a bare remote that stands in for
# origin (CHANGE_ADOPT_REMOTE), a branch with a hand fix in its own worktree. Each case is one design point's refusal, and each fails on origin/main
# (where `adoptBranch` is not read, so the run is a normal run that calls agents).
ADOPT_FIXTURE = CHANGE_COMMON + r"""
const remoteDir = fs.mkdtempSync(path.join(tmpRoot, 'remote-'));
const remote = path.join(remoteDir, 'remote.git');
execFileSync('git', ['init', '--bare', '-q', '-b', 'main', remote]);
gitIn(repo, 'push', '-q', remote, 'main');
const wtDir = path.join(tmpRoot, 'wt-feat');
execFileSync('git', ['-C', repo, 'worktree', 'add', '-q', '-b', 'feat', wtDir, 'main']);
fs.writeFileSync(path.join(wtDir, 'a.txt'), 'hand fix\n');
gitIn(wtDir, 'add', '-A'); gitIn(wtDir, 'commit', '-q', '-m', 'hand fix');
process.env.CHANGE_ADOPT_REMOTE = remote;
// one run; its agents, its end outcome and its adopt rows
const adoptRun = async (extra) => {
  const p = changePayload(repo, { ownerIntent: 'ADOPT-INTENT-SENTINEL', ...extra });
  const r = await runAsync('change', p);
  dropWorktree(repo, r.result);
  return { r, p, rows: logRows().filter((x) => x.run === p.name && x.stage === 'adopt') };
};
"""

ADOPT_TESTS_JS = ADOPT_FIXTURE + r"""
runScenario(async () => {
// a dirty worktree of the branch: refused before any agent, with one adopt row
fs.writeFileSync(path.join(wtDir, 'dirty.txt'), 'x\n');
let x = await adoptRun({ adoptBranch: 'feat' });
same([x.r.result.outcome, x.r.calls.length, x.rows.length, x.rows[0].outcome], ['adopt-dirty-worktree', 0, 1, 'adopt-dirty-worktree'], 'dirty worktree: refused, no agent, one adopt row');
fs.rmSync(path.join(wtDir, 'dirty.txt'));
// the base moved on: the branch does not descend from current main on the remote
gitIn(repo, 'commit', '-q', '--allow-empty', '-m', 'advance main');
gitIn(repo, 'push', '-q', remote, 'main');
x = await adoptRun({ adoptBranch: 'feat' });
same([x.r.result.outcome, x.r.calls.length, x.rows.length], ['adopt-not-rebased', 0, 1], 'not rebased: refused, no agent, one adopt row');
if (!/rebas/i.test(x.r.result.summary) || !/current main/.test(x.r.result.summary) || !/caller/.test(x.r.result.summary)) fail(`not rebased: the message does not name the rebase as the caller's job: ${x.r.result.summary}`);
if (fs.existsSync(recordFileFor(x.p.name))) fail('not rebased: a record was written');
process.env.CHANGE_ADOPT_REMOTE = '';
console.log(JSON.stringify({ ok: true }));
});
"""

ADOPT_PAYLOAD_JS = CHANGE_COMMON + r"""
runScenario(async () => {
// each refusal ends bad-payload before any agent starts
const cases = [{ adoptBranch: '  ' }, { adoptBranch: 'main' }, { adoptBranch: 'master' }, { adoptBranch: 'feat', branch: 'x' }, { adoptBranch: 'feat', slices: [{ name: 's', goal: 'g' }, { name: 't', goal: 'h' }] }, { priorRecord: '/x/y.json' }];
const seen = [];
for (const extra of cases) {
  const p = changePayload(repo, { ownerIntent: 'PAYLOAD-INTENT', ...extra });
  const r = await runAsync('change', p);
  seen.push([JSON.stringify(extra), r.result.outcome, r.calls.length]);
  dropWorktree(repo, r.result);
}
same(seen.map((s) => s[1]), Array(cases.length).fill('bad-payload'), 'every refusal is bad-payload');
same(seen.map((s) => s[2]), Array(cases.length).fill(0), 'no agent starts on a refused payload');
console.log(JSON.stringify({ ok: true }));
});
"""

NORMAL_STEPS_JS = CHANGE_COMMON + r"""
runScenario(async () => {
const p = changePayload(repo, { ownerIntent: 'NORMAL-INTENT' });
const r = await done(p);
const rec = recordOf(r.result);
console.log(JSON.stringify({ outcome: r.result.outcome, steps: stepNames, calls: names(r.calls), adoptRows: logRows().filter((x) => x.run === p.name && x.stage === 'adopt').length, reviewSource: rec.reviewSource, hasIntentText: 'intentText' in rec, approvedIntentText: rec.approvedIntentText }));
});
"""

# #1580 adopt, with an earlier record. A full run on the shared bar completes; its branch gets a hand fix in its own worktree; the adopt run inherits the intent and approval.
ADOPT_PRIOR_JS = ADOPT_FIXTURE + r"""
runScenario(async () => {
const full = changePayload(repo, { bar: 'shared', ownerIntent: 'INHERIT-INTENT-SENTINEL' });
const fr = await runAsync('change', full);
same(fr.result.outcome, 'completed', 'the full run completes');
const fullRec = recordOf(fr.result);
const fwt = fr.result.worktreePath;
const wcr = script.journal['write-change-record'];
if (![wcr.binding, wcr.spotlightSha].every(d => /^[a-f0-9]{64}$/.test(d))) fail('the record must keep both review reuse and spotlight bindings');
fs.writeFileSync(path.join(fwt, 'hand.txt'), 'hand fix\n');
gitIn(fwt, 'add', '-A'); gitIn(fwt, 'commit', '-q', '-m', 'hand fix');
const head = gitIn(fwt, 'rev-parse', 'HEAD').trim();
const p = changePayload(repo, { bar: 'shared', adoptBranch: fr.result.branch, priorRecord: recordFileFor(full.name), planeItem: full.planeItem });
const ar = await runAsync('change', p);
const calls = names(ar.calls);
same(ar.result.outcome, 'completed', 'the adopt run completes');
const planned = calls.filter((c) => c === 'explore-and-plan' || c.startsWith('plan-check') || c.startsWith('revise-plan') || c === 'implement' || c.startsWith('fix-'));
same(planned, [], 'no plan, plan review, build or fix ran');
same(calls.filter((c) => /^(checkin|diff-review)-/.test(c)).sort(), ['checkin-c1-neon', 'checkin-c1-opus', 'diff-review-neon', 'diff-review-opus'], 'the same check-in and diff reviews ran');
const brief = ar.calls.find((c) => c.name === 'diff-review-opus').opts.brief;
if (!brief.includes(`${fullRec.baseSha}..HEAD`)) fail('the diff review does not judge the whole branch against its base');
const rec = recordOf(ar.result);
same([rec.head, rec.reviewSource.kind, rec.reviewSource.intentApprovedBy, rec.intentText, rec.approvedIntentText], [head, 'adopt', 'inherited-record', 'INHERIT-INTENT-SENTINEL', 'INHERIT-INTENT-SENTINEL'], 'the adopt record names the new head, the inherited intent and approval');
if (!String(rec.reviewSource.inheritedRecord).endsWith(`${full.name}.json`)) fail('the adopt record does not name the earlier record');
const row = logRows().find((x) => x.run === p.name && x.stage === 'adopt');
same([row.outcome, row.inherited_record, row.owner_wait_ms, row.head, row.reviews.length], ['completed', true, 0, head, 2], 'the adopt stage row');
// the unmodified merge-gate accepts the adopt record for its head, and checks the inherited intent
const mergeOn = async (recPath, headSha) => { setIntentMode('pass'); setGh({ mergeCommit: squashCommit(fullRec.baseSha, gitIn(fwt, 'rev-parse', headSha + '^{tree}').trim()), pr: { headRefOid: headSha, baseRefOid: fullRec.baseSha, body: `Plane: ${full.planeItem}\n` } }); clearMerges(); return (await runAsync('merge-gate', { project: '/tmp', projectPath: newRepo(), prUrl: 'https://github.com/cartwmic/scratch/pull/41', changeRecord: recPath })).result; };
const mg = await mergeOn(recordFileFor(p.name), head);
same([mg.merged, mg.outcome], [true, 'merged'], 'the unmodified merge-gate merges the adopt record');
same(intentCaptured('messages'), 'INHERIT-INTENT-SENTINEL', 'merge-gate checked the inherited intent');
// a chained adopt run: a second hand fix on the adopted branch, with the first adopt record as its priorRecord
fs.writeFileSync(path.join(fwt, 'hand2.txt'), 'hand fix two\n');
gitIn(fwt, 'add', '-A'); gitIn(fwt, 'commit', '-q', '-m', 'hand fix two');
const head2 = gitIn(fwt, 'rev-parse', 'HEAD').trim();
// the first adopt run closed the item: the owner reopens it for the second hand fix (a closed item is refused by plane-guard)
setPlaneItem(full.planeItem, { state: 'Todo', group: 'unstarted' });
const cp = changePayload(repo, { bar: 'shared', adoptBranch: fr.result.branch, priorRecord: recordFileFor(p.name), planeItem: full.planeItem });
const cr = await runAsync('change', cp);
same([cr.result.outcome, names(cr.calls).filter((c) => /^(explore-and-plan|implement|plan-check|revise-plan|fix-)/.test(c)).length], ['completed', 0], 'the chained adopt run completes with no plan, build or fix');
const crec = recordOf(cr.result);
same([crec.head, crec.reviewSource.intentApprovedBy, crec.intentText], [head2, 'inherited-record', 'INHERIT-INTENT-SENTINEL'], 'the chained record names the second head and the inherited intent');
const cmg = await mergeOn(recordFileFor(cp.name), head2);
same([cmg.merged, cmg.outcome], [true, 'merged'], 'the unmodified merge-gate merges the chained adopt record');
// the adopt run works in the full run's worktree: one removal covers both
dropWorktree(repo, cr.result);
console.log(JSON.stringify({ ok: true }));
});
"""

# #1580 adopt gaps decision: the owner's Continue re-checks the same commit (no fix, no build), and Sign off (with a reason) records that commit only; a blank reason ends the run with no record.
def adopt_owner_js(body):
    """One adopt-gaps scenario per run: each needs a fresh fixture, because the branch is checked out in the worktree a run keeps."""
    return ADOPT_FIXTURE + "runScenario(async () => {\n" + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n"


ADOPT_GAPS_CONTINUE_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => (n.startsWith('adopt-gaps') ? { choice: 'continue' } : 'approve');
const cp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const cr = await runAsync('change', cp);
const ccalls = names(cr.calls);
same([cr.result.outcome, ccalls.filter((c) => c.startsWith('fix-')).length, ccalls.filter((c) => c.startsWith('checkin-c2-')).length > 0], ['completed', 0, true], 'continue checks the same commit again, with no fix, and completes');
const crec = recordOf(cr.result);
same([crec.checkin.state, crec.checkin.head === crec.head], ['passed', true], 'the continued record has a passed check-in on the head');
same(logRows().filter((x) => x.run === cp.name && x.stage === 'adopt-gaps').map((x) => x.outcome), ['continue'], 'the adopt-gaps row says continue');
dropWorktree(repo, cr.result);
""")

ADOPT_GAPS_SIGNOFF_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => (n.startsWith('adopt-gaps') ? { choice: 'sign-off', reason: 'owner accepts the gaps' } : 'approve');
const sp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const sr = await runAsync('change', sp);
const scalls = names(sr.calls);
same([sr.result.outcome, scalls.filter((c) => c.startsWith('fix-')).length, scalls.includes('diff-review-opus')], ['completed', 0, true], 'sign-off goes on to the diff review, with no fix: ' + sr.result.summary);
const srec = recordOf(sr.result);
same([srec.checkin, srec.reviewSource.kind], [{ state: 'signed-off', head: srec.head, reason: 'owner accepts the gaps' }, 'adopt'], 'the record holds the sign-off on the reviewed commit and its reason');
dropWorktree(repo, sr.result);
""")

ADOPT_GAPS_BLANK_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => (n.startsWith('adopt-gaps') ? { choice: 'sign-off', reason: '   ' } : 'approve');
const bp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const br = await runAsync('change', bp);
same([br.result.outcome, fs.existsSync(recordFileFor(bp.name))], ['checkin-failed', false], 'a blank sign-off reason ends checkin-failed with no record');
""")

# #1580 adopt, no earlier record, shared bar: no intent is refused; the owner's stop ends the run with nothing reviewed or written; the owner's approve runs the checks and records the approval.
ADOPT_GATE_JS = ADOPT_FIXTURE + r"""
const adoptNoDrop = async (extra) => {
  const p = changePayload(repo, { bar: 'shared', ...extra });
  const r = await runAsync('change', p);
  return { r, p, rows: logRows().filter((x) => x.run === p.name && x.stage === 'adopt') };
};
runScenario(async () => {
// a publisher that gives each intent review its own id, so the owner's question, the watch and the final comment check can be seen to name it
const pubCounter = path.join(tmpRoot, 'adopt-pub-counter');
fs.writeFileSync(pubCounter, '0');
process.env.CHANGE_SHARTIFACT_BIN = fakeBin('adopt-publish', `c=$(cat '${pubCounter}'); c=$((c+1)); echo $c > '${pubCounter}'; echo "adopt$c"; echo "https://shartifacts.example.com/view/adopt$c"`);
let x = await adoptNoDrop({ adoptBranch: 'feat' });
same([x.r.result.outcome, x.r.calls.length], ['bad-payload', 0], 'no intent on the shared bar is refused before any agent');
script.answer = (name) => (name === 'approve-adopt-intent' ? 'stop' : 'approve');
x = await adoptNoDrop({ adoptBranch: 'feat', ownerIntent: 'GATE-INTENT-SENTINEL' });
same([x.r.result.outcome, x.r.calls.length, fs.existsSync(recordFileFor(x.p.name))], ['adopt-rejected', 0, false], 'the owner stops: no reviewer runs and no record is written');
same(asks.map((a) => a.name).includes('approve-adopt-intent'), true, 'the owner was asked at the adopt gate');
same([x.rows.length, x.rows[0].outcome, typeof x.rows[0].owner_wait_ms], [1, 'adopt-rejected', 'number'], 'one adopt row, with the owner wait');
script.answer = () => 'approve';
x = await adoptNoDrop({ adoptBranch: 'feat', ownerIntent: 'GATE-INTENT-SENTINEL' });
same(x.r.result.outcome, 'completed', 'the owner approves: the adopt run completes');
const approvedRec = recordOf(x.r.result);
same([approvedRec.reviewSource.intentApprovedBy, approvedRec.intentText], ['owner-gate', 'GATE-INTENT-SENTINEL'], 'the record carries the approved intent and who approved it');
setIntentMode('pass');
setGh({ mergeCommit: squashCommit(approvedRec.baseSha, gitIn(repo, 'rev-parse', approvedRec.head + '^{tree}').trim()), pr: { headRefOid: approvedRec.head, baseRefOid: approvedRec.baseSha, body: `Plane: ${x.p.planeItem}\n` } }); clearMerges();
const gmg = (await runAsync('merge-gate', { project: '/tmp', projectPath: newRepo(), prUrl: 'https://github.com/cartwmic/scratch/pull/41', changeRecord: recordFileFor(x.p.name) })).result;
same([gmg.merged, gmg.outcome, intentCaptured('messages')], [true, 'merged', 'GATE-INTENT-SENTINEL'], 'the unmodified merge-gate merges the owner-gated adopt record and checks its intent');
// an intent longer than a question shows: the question names the file, and the file holds all of it
const LONG = `LONG-INTENT ${'x'.repeat(1600)} TAIL-SENTINEL`;
script.answer = () => 'approve';
x = await adoptNoDrop({ adoptBranch: 'feat', ownerIntent: LONG });
same(x.r.result.outcome, 'completed', 'the long intent is approved and the run completes');
const gateAsk = asks.filter((a) => a.name === 'approve-adopt-intent').pop();
const files = fs.readdirSync(os.tmpdir()).filter((n) => n.includes(x.p.name) && n.endsWith('-adopt-intent.md'));
same(files.length, 1, 'one readable adopt-intent file for the run');
const body = fs.readFileSync(path.join(os.tmpdir(), files[0]), 'utf8');
same([gateAsk.opts.title.includes(path.join(os.tmpdir(), files[0])), gateAsk.opts.title.includes('TAIL-SENTINEL'), body.includes('TAIL-SENTINEL'), body.includes('Branch: feat at ')], [true, false, true, true], 'the question names the file; the file holds the whole intent and the branch; the question does not cut it');
// the intent is published on shartifacts like the plan's intent review: the row says so, the question links it, and comment-sync watches it and the final check reads its id
const pub = logRows().find((r) => r.run === x.p.name && r.stage === 'adopt-intent-artifact');
same([pub.publish, /^adopt\d+$/.test(pub.shartifact), pub.url === `https://shartifacts.example.com/view/${pub.shartifact}`, gateAsk.opts.links?.[0]?.url === pub.url], ['published', true, true, true], 'the adopt intent review is published, and the approval question links it');
same([csCalls().includes(`watch --shartifact ${pub.shartifact}`), csCalls().includes(`check --shartifact ${pub.shartifact}`)], [true, true], 'comment-sync watches the adopt intent review, and the final comment check reads its id');
dropWorktree(repo, x.r.result);
console.log(JSON.stringify({ ok: true }));
});
"""

# #1580 adopt: the branch moves while the owner decides, or during the review (both refused, no record); one reviewer fails (review-failed, nothing fixed, nothing recorded).
ADOPT_HALT_JS = ADOPT_FIXTURE + r"""
const adoptNoDrop = async (extra) => {
  const p = changePayload(repo, { bar: 'shared', ownerIntent: 'HALT-INTENT-SENTINEL', ...extra });
  const r = await runAsync('change', p);
  return { r, p, rows: logRows().filter((x) => x.run === p.name && x.stage === 'adopt') };
};
const branchOn = (b) => {
  const d = path.join(tmpRoot, `wt-${b}`);
  execFileSync('git', ['-C', repo, 'worktree', 'add', '-q', '-b', b, d, 'main']);
  fs.writeFileSync(path.join(d, `${b}.txt`), 'x\n');
  gitIn(d, 'add', '-A'); gitIn(d, 'commit', '-q', '-m', `hand fix ${b}`);
  return d;
};
runScenario(async () => {
const d1 = branchOn('movegate');
script.answer = (name) => { if (name === 'approve-adopt-intent') gitIn(d1, 'commit', '-q', '--allow-empty', '-m', 'moved while the owner decided'); return 'approve'; };
let x = await adoptNoDrop({ adoptBranch: 'movegate' });
same([x.r.result.outcome, x.r.calls.length, fs.existsSync(recordFileFor(x.p.name))], ['adopt-head-moved', 0, false], 'a move while the owner decides: refused, no reviewer, no record');
dropWorktree(repo, x.r.result);
reset();
const d2 = branchOn('movereview');
scripted({ 'diff-review-opus': (name) => { gitIn(d2, 'commit', '-q', '--allow-empty', '-m', 'moved during the review'); return passReply(name); } });
x = await adoptNoDrop({ adoptBranch: 'movereview' });
same([x.r.result.outcome, fs.existsSync(recordFileFor(x.p.name))], ['adopt-head-moved', false], 'a move during the review: refused after it, no record');
dropWorktree(repo, x.r.result);
reset();
branchOn('onefails');
scripted({ 'diff-review-neon': () => 'VERDICT: FAIL\nNEON-FAIL-SENTINEL' });
x = await adoptNoDrop({ adoptBranch: 'onefails' });
same([x.r.result.outcome, names(x.r.calls).filter((c) => c.startsWith('fix-')).length, fs.existsSync(recordFileFor(x.p.name))], ['review-failed', 0, false], 'one reviewer fails: review-failed, no fix, no record');
same(x.rows[0].reviews.map((r) => [r.name, r.verdict]), [['opus', 'pass'], ['neon', 'fail']], 'the adopt stage row carries the verdicts');
dropWorktree(repo, x.r.result);
console.log(JSON.stringify({ ok: true }));
});
"""
# #1580 adopt: an earlier record is trusted only when it proves itself. Each untrusted record, and a name that is already a record, ends before any agent with no record written.
ADOPT_REFUSE_JS = ADOPT_FIXTURE + r"""
runScenario(async () => {
script.answer = () => 'approve';
const full = changePayload(repo, { bar: 'shared', ownerIntent: 'REFUSE-INTENT-SENTINEL' });
const fr = await runAsync('change', full);
same(fr.result.outcome, 'completed', 'the full run completes');
const branch = fr.result.branch;
fs.writeFileSync(path.join(fr.result.worktreePath, 'refuse.txt'), 'hand fix\n');
gitIn(fr.result.worktreePath, 'add', '-A'); gitIn(fr.result.worktreePath, 'commit', '-q', '-m', 'hand fix');
const realRecord = recordFileFor(full.name);
const original = fs.readFileSync(realRecord, 'utf8');
const rec = JSON.parse(original);
// one refusal: the adopt run ends before any agent, with one adopt row and no record for its own name
const refuse = async (what, want, why, priorRecord, extra = {}) => {
  const p = changePayload(repo, { bar: 'shared', adoptBranch: branch, priorRecord, planeItem: full.planeItem, ...extra });
  const r = await runAsync('change', p);
  const rows = logRows().filter((x) => x.run === p.name && x.stage === 'adopt');
  same([r.result.outcome, r.calls.length, rows.length, rows.length ? rows[0].outcome : null, fs.existsSync(recordFileFor(p.name)), new RegExp(why).test(r.result.summary)], [want, 0, 1, want, false, true], `${what}: refused before any agent, one adopt row, no record`);
};
// a copy outside change-records/
const outsideDir = fs.mkdtempSync(path.join(tmpRoot, 'outside-'));
const copy = path.join(outsideDir, path.basename(realRecord));
fs.writeFileSync(copy, original);
await refuse('a copy outside change-records', 'adopt-failed', 'is not the change record of run', copy);
// a record in change-records/ that workflows.jsonl has no history for
const forgedPath = recordFileFor('forgedrun');
fs.writeFileSync(forgedPath, JSON.stringify({ ...rec, name: 'forgedrun' }));
await refuse('a forged record with no history', 'adopt-failed', 'is not in this repo', forgedPath);
// the intent text edited after the run: its digest no longer matches the one the run logged
fs.writeFileSync(realRecord, JSON.stringify({ ...rec, approvedIntentText: 'TAMPERED-INTENT' }));
await refuse('an edited intent', 'adopt-failed', 'does not match the digest', realRecord);
fs.writeFileSync(realRecord, original);
// a check-in merge-gate would refuse: an unknown state, then a check-in on another head
fs.writeFileSync(realRecord, JSON.stringify({ ...rec, checkin: { ...rec.checkin, state: 'bogus' } }));
await refuse('a bogus check-in state', 'adopt-failed', 'no valid check-in state', realRecord);
fs.writeFileSync(realRecord, JSON.stringify({ ...rec, checkin: { ...rec.checkin, head: 'a'.repeat(40) } }));
await refuse('a check-in on another head', 'adopt-failed', 'different head', realRecord);
fs.writeFileSync(realRecord, original);
// a record from another repo: a personal-bar run logs under cartwmic/scratch, so a shared-bar adopt run refuses it as not this repo's history
const pfull = changePayload(repo, { bar: 'personal', ownerIntent: 'PERSONAL-INTENT' });
const pfr = await runAsync('change', pfull);
same(pfr.result.outcome, 'completed', 'the personal run completes');
await refuse('a record from another repo', 'adopt-failed', 'is not in this repo', recordFileFor(pfull.name), { adoptBranch: pfr.result.branch, planeItem: pfull.planeItem });
// a name that is already a record: refused before any agent, and the record is left as it was
const clash = changePayload(repo, { bar: 'shared', adoptBranch: branch, priorRecord: realRecord, planeItem: full.planeItem, name: full.name, ownerIntent: 'CLASH-INTENT' });
const cl = await runAsync('change', clash);
same([cl.result.outcome, cl.calls.length, fs.readFileSync(realRecord, 'utf8') === original], ['bad-payload', 0, true], 'a taken name: refused before any agent, the record is untouched');
dropWorktree(repo, pfr.result);
dropWorktree(repo, fr.result);
console.log(JSON.stringify({ ok: true }));
});
"""

# #1580 adopt: the dropped-asks check-in finds gaps on the adopted head. An adopt run never fixes code: it ends checkin-failed, with no fix and no record.
ADOPT_GAPS_JS = ADOPT_FIXTURE + r"""
runScenario(async () => {
script.answer = (n) => (n.startsWith('adopt-gaps') ? { choice: 'stop' } : 'approve');
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
const gp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const gr = await runAsync('change', gp);
same([gr.result.outcome, names(gr.calls).filter((c) => c.startsWith('fix-')).length, fs.existsSync(recordFileFor(gp.name))], ['checkin-failed', 0, false], 'check-in gaps: checkin-failed, no fix, no record');
same(logRows().filter((x) => x.run === gp.name && x.stage === 'adopt').map((x) => x.outcome), ['checkin-failed'], 'the adopt row says checkin-failed');
dropWorktree(repo, gr.result);
console.log(JSON.stringify({ ok: true }));
});
"""

# The normal run checks pragmatism before the existing reviewers, with no extra agents.
NORMAL_STEPS = ["resolve-thread", "load-seat-models", "resolve-bar", "plane-start", "write-plan-file-x", "mark-explore-start", "usage-explore-and-plan", "log-explore", "read-plan-file-x", "check-plan", "mark-plan-check-start", "usage-plan-check-opus", "usage-plan-check-neon", "log-plan-check", "write-plan-artifact", "plane-progress-plan-artifact", "log-plan-gate", "check-worktree-preconditions", "mark-implement-start", "plane-progress-build-started", "usage-implement", "resolve-worktree", "check-worktree-base", "log-implement", "commit-work", "tier0-preflight", "capture-proof", "usage-checkin-c1-opus", "usage-checkin-c1-neon", "log-checkin-c1", "verify-change", "tree-baseline", "pragmatism", "spotter", "mark-review-start", "usage-diff-review-opus", "usage-diff-review-neon", "check-review-deferrals", "log-review", "plane-progress-diff-review", "agent-reports-read", "final-tree-check", "write-change-record", "plane-progress-completed", "record-completion", "log-usage-total", "plane-close", "notify-run-end"]
NORMAL_CALLS = ["explore-and-plan", "plan-check-opus", "plan-check-neon", "implement", "checkin-c1-opus", "checkin-c1-neon", "diff-review-opus", "diff-review-neon"]


class ChangeAdoptTests(unittest.TestCase):
    """#1580: a change run adopts an existing branch. Each test is one design point; each fails on origin/main."""

    def test_pragmatism_requires_reassessment_from_existing_reviewers(self):
        run_harness("pragmatism", ADOPT_FIXTURE + r"""
runScenario(async () => {
  process.env.TEST_JUDGE = 'reassess';
  scripted({ 'diff-review-*': { verdict: 'pass', findings: '', deferrals: [], simplerAlternative: '  ' } });
  const { r, p } = await adoptRun({ adoptBranch: 'feat' });
  const input = JSON.parse(fs.readFileSync(path.join(intentCapture, 'pragmatism'), 'utf8'));
  if (!input.intent.includes('ADOPT-INTENT-SENTINEL') || !input.summary.includes('a.txt')) fail('missing original intent or diff');
  same(logRows().filter(x => x.run === p.name && x.stage === 'pragmatism').map(x => x.outcome), ['reassess'], 'one judge decision');
  if (r.result.outcome === 'completed' || fs.existsSync(recordFileFor(p.name))) fail('a blank reassessment passed');
  for (const [word, expected] of [['clear', false], ['reassess', true], ['garbage', true]]) {
    process.env.TEST_JUDGE = word;
    scripted({ implement: writes('small.txt'), 'diff-review-*': (name, opts) => {
      same(!!opts.returns.simplerAlternative, expected, 'review contract');
      same(opts.brief.includes('simplerAlternative'), expected, 'review brief');
      return { verdict: 'pass', findings: [], notes: '', deferrals: [], ...(expected ? { simplerAlternative: 'The required file already consists of a single line.' } : {}) };
    } });
    const run = await done(changePayload(repo, { goal: 'write one line' }));
    same(run.result.outcome, 'completed', 'reviewers can accept justified work');
    same(run.calls.filter(c => c.name.startsWith('diff-review-')).length, 2, 'no extra reviewers');
  }
  delete process.env.TEST_JUDGE;
  console.log(JSON.stringify({ok:true}));
});
""")

    def test_change_adopt_fails_closed_when_head_does_not_descend_from_current_main(self):
        run_harness("adopt-not-rebased", ADOPT_TESTS_JS)

    def test_change_adopt_refuses_a_bad_payload_before_any_agent_starts(self):
        run_harness("adopt-payload", ADOPT_PAYLOAD_JS)

    def test_change_adopt_with_prior_record_skips_plan_and_build_and_records_the_new_head(self):
        run_harness("adopt-prior", ADOPT_PRIOR_JS)

    def test_change_adopt_without_prior_record_requires_owner_gate_on_shared_bar(self):
        run_harness("adopt-gate", ADOPT_GATE_JS)

    def test_change_adopt_fails_closed_when_branch_moves_or_a_reviewer_fails(self):
        run_harness("adopt-halt", ADOPT_HALT_JS)

    def test_change_adopt_refuses_an_earlier_record_it_cannot_trust_and_a_name_already_taken(self):
        run_harness("adopt-refuse", ADOPT_REFUSE_JS)

    def test_change_adopt_ends_checkin_failed_on_gaps_with_no_fix_and_no_record(self):
        run_harness("adopt-gaps", ADOPT_GAPS_JS)

    def test_change_adopt_gaps_owner_continue_checks_the_same_commit_again_with_no_fix(self):
        run_harness("adopt-gaps-continue", ADOPT_GAPS_CONTINUE_JS)

    def test_change_adopt_gaps_owner_sign_off_records_the_reviewed_commit_and_reason(self):
        run_harness("adopt-gaps-signoff", ADOPT_GAPS_SIGNOFF_JS)

    def test_change_adopt_gaps_owner_blank_sign_off_reason_records_nothing(self):
        run_harness("adopt-gaps-blank", ADOPT_GAPS_BLANK_JS)

    def test_change_rejects_a_committed_fault_before_proof_checkin_or_diff_review(self):
        run_harness("tier0-fault", CHANGE_COMMON + r"""
runScenario(async () => {
  scripted({ implement: writes('bad.txt', 'trailing space ' + '\n') });
  const p = changePayload(repo, { ownerIntent: 'Keep the file clean', verifyCommand: 'touch proof-started' });
  const r = await runAsync('change', p);
  same(r.result.outcome, 'verify-failed', 'a deterministic error ends the run');
  if (!r.result.summary.includes('git-diff') || !r.result.summary.includes('bad.txt')) fail(r.result.summary);
  same(stepNames.includes('capture-proof'), false, 'proof was never scheduled');
  same(fs.existsSync(path.join(r.result.worktreePath, 'proof-started')), false, 'verify command did not run');
  same(names(r.calls).filter(n => /^(checkin-|diff-review-)/.test(n)), [], 'no review of a broken head');
  same(fs.existsSync(recordFileFor(p.name)), false, 'no accepted record');
  const row = JSON.parse(fs.readFileSync(path.join(tmpState, 'agent-ops/tier0-preflight.jsonl'), 'utf8'));
  same([row.outcome, row.caught, row.head], ['failed', ['git-diff'], gitIn(r.result.worktreePath, 'rev-parse', 'HEAD').trim()], 'the failing head was logged');
  dropWorktree(repo, r.result);
  console.log(JSON.stringify({ ok: true }));
});
""")

    def test_change_normal_run_record_shape_step_sequence_and_merge_gate_path_unchanged(self):
        out = run_harness("normal-steps", NORMAL_STEPS_JS)
        self.assertEqual(out["outcome"], "completed")
        self.assertEqual(out["steps"], NORMAL_STEPS)
        self.assertEqual(out["calls"], NORMAL_CALLS)
        self.assertEqual(out["adoptRows"], 0)
        # a full run's record names its review source and carries no intentText (merge-gate takes its unchanged path)
        self.assertEqual(out["reviewSource"], {"kind": "full"})
        self.assertFalse(out["hasIntentText"])
        self.assertEqual(out["approvedIntentText"], "NORMAL-INTENT")


def repair_note_js(body):
    """A change run on the normal path (CHANGE_COMMON), one scenario per run: the repair cards' answers and the builder briefs are checked."""
    return CHANGE_COMMON + "runScenario(async () => {\n" + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n"


REPAIR_NOTE_GAPS_JS = repair_note_js(r"""
const GAPS = 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1';
const fixWrites = (name, opts, ctx) => writes(`${name}.txt`)(name, opts, ctx);
scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-gaps-*': fixWrites });
script.answer = (n) => (n === 'repair-stop-gaps-r2' ? { choice: 'continue', reason: 'NOTE-GAPS-SENTINEL' } : n === 'repair-stop-gaps-r3' ? { choice: 'continue' } : 'abort');
const p = changePayload(repo, { ownerIntent: 'NOTE-INTENT-SENTINEL' });
const r = await runAsync('change', p);
const fixes = r.calls.filter((c) => c.name.startsWith('fix-gaps-'));
const brief = (n) => (fixes.find((c) => c.name === n) || { opts: { brief: '' } }).opts.brief;
same(fixes.map((c) => c.name).slice(0, 2), ['fix-gaps-f1', 'fix-gaps-f2'], 'two gaps fixes ran');
same(brief('fix-gaps-f1').includes('NOTE-GAPS-SENTINEL'), false, 'the first fix has no owner note');
same([brief('fix-gaps-f2').includes('NOTE-GAPS-SENTINEL'), brief('fix-gaps-f2').includes('a.txt:1'), brief('fix-gaps-f2').includes('NOTE-INTENT-SENTINEL')], [true, true, true], 'the Continue fix has the note, the findings and the Owner Intent');
fixes.filter((c) => c.name !== 'fix-gaps-f2').forEach((c) => { if (c.opts.brief.includes('NOTE-GAPS-SENTINEL')) fail(`${c.name} inherited a note from an earlier round`); });
dropWorktree(repo, r.result);
""")

REPAIR_NOTE_REVIEW_JS = repair_note_js(r"""
const fixWrites = (name, opts, ctx) => writes(`${name}.txt`)(name, opts, ctx);
scripted({ implement: writes('a.txt'), 'diff-review-*': 'VERDICT: FAIL\nneeds more', 'fix-review-*': fixWrites });
script.answer = (n) => (n === 'repair-stop-review-r2' ? { choice: 'continue', reason: 'NOTE-REVIEW-SENTINEL' } : 'abort');
const p = changePayload(repo, { ownerIntent: 'NOTE-INTENT-SENTINEL' });
const r = await runAsync('change', p);
const fixes = r.calls.filter((c) => c.name.startsWith('fix-review-'));
const brief = (n) => (fixes.find((c) => c.name === n) || { opts: { brief: '' } }).opts.brief;
same(fixes.map((c) => c.name).slice(0, 2), ['fix-review-f1', 'fix-review-f2'], 'two review fixes ran');
same(brief('fix-review-f1').includes('NOTE-REVIEW-SENTINEL'), false, 'the first review fix has no owner note');
same([brief('fix-review-f2').includes('NOTE-REVIEW-SENTINEL'), brief('fix-review-f2').includes('NOTE-INTENT-SENTINEL')], [true, true], 'the Continue review fix has the note and the Owner Intent');
dropWorktree(repo, r.result);
""")


# A transient outage at the final owner-comment check pauses the run on a card. Retry reads the comments again; the reviews are not redone and the record is written once.
CHANGE_OUTAGE_JS = repair_note_js(r"""
const run = async (answer, mode) => {
  setCs('clean');
  scripted({ implement: writes('a.txt'), 'diff-review-*': () => { setCs('unavailable'); return 'VERDICT: PASS'; } });
  script.answer = (n) => (n.startsWith('comment-sync-outage') ? answer(n) : 'approve');
  const p = changePayload(repo, { commentSync: { shartifact: 'abc123' } });
  const r = await runAsync('change', p);
  return { p, r, calls: names(r.calls) };
};
const retryClean = await run(() => (setCs('clean'), { choice: 'retry' }));
same([retryClean.r.result.outcome, retryClean.calls.filter((c) => c.startsWith('implement')).length, retryClean.calls.filter((c) => c.startsWith('diff-review-')).length, fs.existsSync(recordFileFor(retryClean.p.name))], ['completed', 1, 2, true], 'an outage, then Retry reads clean: one record, no second build or review');
same(logRows().filter((x) => x.run === retryClean.p.name && x.stage === 'comment-sync-outage').map((x) => x.outcome), ['retry'], 'the outage row says retry, once');
dropWorktree(repo, retryClean.r.result);
const retryUnread = await run(() => (setCs('unread'), { choice: 'retry' }));
same([retryUnread.r.result.outcome, fs.existsSync(recordFileFor(retryUnread.p.name))], ['comments-unread', false], 'an outage, then Retry reads unread: comments-unread, no record');
dropWorktree(repo, retryUnread.r.result);
const stopped = await run(() => ({ choice: 'stop' }));
same([stopped.r.result.outcome, fs.existsSync(recordFileFor(stopped.p.name))], ['comment-sync-unavailable', false], 'Stop during an outage: comment-sync-unavailable, no record');
dropWorktree(repo, stopped.r.result);
""")


class ChangeRepairNoteTests(unittest.TestCase):
    """The owner's note on a Continue goes to that one repair's builder."""

    def test_continue_note_reaches_the_gaps_repair_brief_and_no_later_round(self):
        run_harness("repair-note-gaps", REPAIR_NOTE_GAPS_JS)

    def test_final_comment_outage_pauses_on_a_card_and_retry_records_once(self):
        run_harness("change-outage", CHANGE_OUTAGE_JS)

    def test_continue_note_reaches_the_review_repair_brief(self):
        run_harness("repair-note-review", REPAIR_NOTE_REVIEW_JS)


# The owner-gap cases the dropped-asks check-in found as missing: a moved branch, a tracked edit, an untracked verify cache, a gap card timeout.
ADOPT_GAPS_MOVE_SIGNOFF_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => {
  if (!n.startsWith('adopt-gaps')) return 'approve';
  gitIn(wtDir, 'commit', '-q', '--allow-empty', '-m', 'moved before sign-off');
  return { choice: 'sign-off', reason: 'owner accepts the gaps' };
};
const mp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const mr = await runAsync('change', mp);
same([mr.result.outcome, names(mr.calls).filter((c) => c.startsWith('diff-review-')).length, fs.existsSync(recordFileFor(mp.name))], ['adopt-head-moved', 0, false], 'a branch that moves before sign-off: adopt-head-moved, no review, no record');
dropWorktree(repo, mr.result);
""")

ADOPT_GAPS_MOVE_CONTINUE_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => {
  if (!n.startsWith('adopt-gaps')) return 'approve';
  gitIn(wtDir, 'commit', '-q', '--allow-empty', '-m', 'moved before the re-check');
  return { choice: 'continue' };
};
const mp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const mr = await runAsync('change', mp);
same([mr.result.outcome, names(mr.calls).filter((c) => c.startsWith('checkin-c2-')).length, fs.existsSync(recordFileFor(mp.name))], ['adopt-head-moved', 0, false], 'a branch that moves before a Continue re-check: adopt-head-moved, no second check-in, no record');
dropWorktree(repo, mr.result);
""")

ADOPT_GAPS_TRACKED_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => {
  if (!n.startsWith('adopt-gaps')) return 'approve';
  fs.writeFileSync(path.join(wtDir, 'a.txt'), 'tracked edit\n');
  return { choice: 'sign-off', reason: 'owner accepts the gaps' };
};
const tp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const tr = await runAsync('change', tp);
same([tr.result.outcome, names(tr.calls).filter((c) => c.startsWith('diff-review-')).length, fs.existsSync(recordFileFor(tp.name))], ['adopt-head-moved', 0, false], 'a tracked edit before sign-off: adopt-head-moved, no review, no record');
dropWorktree(repo, tr.result);
""")

# The verify command leaves an untracked cache in the worktree. The re-checks allow untracked files, so Continue then Sign off still go through; a tracked change would still fail.
ADOPT_GAPS_CACHE_JS = adopt_owner_js(r"""
scripted({ 'checkin-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.answer = (n) => (n === 'adopt-gaps-c1' ? { choice: 'continue' } : n === 'adopt-gaps-c2' ? { choice: 'sign-off', reason: 'cache run accepted' } : 'approve');
const kp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL', verifyCommand: 'mkdir -p build-cache && echo x > build-cache/x.bin' });
const kr = await runAsync('change', kp);
const kcalls = names(kr.calls);
same([kr.result.outcome, kcalls.includes('checkin-c2-opus'), fs.existsSync(path.join(wtDir, 'build-cache', 'x.bin'))], ['completed', true, true], 'the verify cache is untracked; the re-check still runs: ' + kr.result.summary);
const krec = recordOf(kr.result);
same([krec.checkin, krec.head], [{ state: 'signed-off', head: krec.head, reason: 'cache run accepted' }, krec.head], 'sign-off after the cache records the reviewed commit and reason');
dropWorktree(repo, kr.result);
""")

ADOPT_GAPS_TIMEOUT_JS = adopt_owner_js(r"""
scripted({ 'checkin-c1-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1' });
script.timeoutAsks.add('adopt-gaps-c1');
const tp = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'GAPS-INTENT-SENTINEL' });
const tr = await runAsync('change', tp);
same([tr.result.outcome, names(tr.calls).filter((c) => c.startsWith('fix-')).length, fs.existsSync(recordFileFor(tp.name))], ['checkin-failed', 0, false], 'an unanswered gap card ends checkin-failed with no fix and no record');
dropWorktree(repo, tr.result);
""")

# A repair that calls a builder after a budget card: the owner's note goes into that round's brief only. The budget is 1 ms so the card opens on the second gaps round.
REPAIR_BUDGET_GAPS_JS = repair_note_js(r"""
process.env.CHANGE_REPAIR_BUDGET_MS = '1';
const fixWrites = (name, opts, ctx) => writes(`${name}.txt`)(name, opts, ctx);
scripted({ implement: writes('a.txt'), 'checkin-*': 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.txt:1', 'fix-gaps-*': fixWrites });
queueChurn('progress');
script.answer = (n) => (n === 'repair-budget-gaps-c2' ? { choice: 'continue', reason: 'BUDGET-GAPS-NOTE' } : 'abort');
const p = changePayload(repo, { ownerIntent: 'NOTE-INTENT-SENTINEL' });
const r = await runAsync('change', p);
const fixes = r.calls.filter((c) => c.name.startsWith('fix-gaps-'));
const brief = (n) => (fixes.find((c) => c.name === n) || { opts: { brief: '' } }).opts.brief;
same(asks.map((a) => a.name).includes('repair-budget-gaps-c2'), true, 'the gaps budget card opened');
same(fixes.map((c) => c.name).slice(0, 2), ['fix-gaps-f1', 'fix-gaps-f2'], 'two gaps fixes ran after the budget card');
same(brief('fix-gaps-f1').includes('BUDGET-GAPS-NOTE'), false, 'the first gaps fix has no budget note');
same([brief('fix-gaps-f2').includes('BUDGET-GAPS-NOTE'), brief('fix-gaps-f2').includes('a.txt:1'), brief('fix-gaps-f2').includes('NOTE-INTENT-SENTINEL')], [true, true, true], 'the gaps budget Continue fix has the note, the findings and the Owner Intent');
dropWorktree(repo, r.result);
""")

# A review repair after a budget card with Continue and no note: the brief has the findings and the Owner Intent, and no note block.
REPAIR_BUDGET_REVIEW_JS = repair_note_js(r"""
process.env.CHANGE_REPAIR_BUDGET_MS = '1';
const fixWrites = (name, opts, ctx) => writes(`${name}.txt`)(name, opts, ctx);
scripted({ implement: writes('a.txt'), 'diff-review-*': 'VERDICT: FAIL\nBUDGET-FINDING-SENTINEL the check repeats', 'fix-review-*': fixWrites });
queueChurn('progress');
script.answer = (n) => (n === 'repair-budget-review-f1' ? { choice: 'continue' } : 'abort');
const p = changePayload(repo, { ownerIntent: 'NOTE-INTENT-SENTINEL' });
const r = await runAsync('change', p);
const fixes = r.calls.filter((c) => c.name.startsWith('fix-review-'));
const brief = (n) => (fixes.find((c) => c.name === n) || { opts: { brief: '' } }).opts.brief;
same(asks.map((a) => a.name).includes('repair-budget-review-f1'), true, 'the review budget card opened');
same(fixes.map((c) => c.name).slice(0, 2), ['fix-review-f1', 'fix-review-f2'], 'two review fixes ran after the budget card');
same([brief('fix-review-f2').includes("Owner's note"), brief('fix-review-f2').includes('BUDGET-FINDING-SENTINEL'), brief('fix-review-f2').includes('NOTE-INTENT-SENTINEL')], [false, true, true], 'Continue with no note: no note block, the review finding and Owner Intent kept');
dropWorktree(repo, r.result);
""")

# The final comment outage: a card timeout re-asks quietly (no second notice), the run stays held, and Retry on the re-ask writes exactly one record.
CHANGE_OUTAGE_TIMEOUT_JS = repair_note_js(r"""
setCs('clean');
scripted({ implement: writes('a.txt'), 'diff-review-*': () => { setCs('unavailable'); return 'VERDICT: PASS'; } });
script.timeoutAsks.add('comment-sync-outage-n1');
script.answer = (n) => { if (n === 'comment-sync-outage-n2') { setCs('clean'); return { choice: 'retry' }; } return 'approve'; };
const p = changePayload(repo, { commentSync: { shartifact: 'abc123' } });
const r = await runAsync('change', p);
const calls = names(r.calls);
same([r.result.outcome, calls.filter((c) => c.startsWith('implement')).length, calls.filter((c) => c.startsWith('diff-review-')).length, fs.existsSync(recordFileFor(p.name))], ['completed', 1, 2, true], 'a card timeout re-asks; Retry then clean: one record, no second build or review');
same(asks.map((a) => a.name).filter((n) => n.startsWith('comment-sync-outage')), ['comment-sync-outage-n1', 'comment-sync-outage-n2'], 'the timed-out card is asked again');
same(logRows().filter((x) => x.run === p.name && x.stage === 'ask-owner' && x.outcome === 'ask-notified' && String(x.ask).startsWith('comment-sync-outage')).map((x) => [x.ask, x.notifyOff === true]), [['comment-sync-outage-n1', false], ['comment-sync-outage-n2', true]], 'the first card sent its notice; the quiet re-ask sent none');
same(logRows().filter((x) => x.run === p.name && x.stage === 'comment-sync-outage').map((x) => x.outcome), ['timeout', 'retry'], 'the outage rows: the timeout, then the retry');
dropWorktree(repo, r.result);
""")

# Combined targets: a local failure outranks unread, unread outranks an outage, and an outage alone is not a pause at the start check.
CHANGE_RANK_JS = repair_note_js(r"""
const rankBin = (prCode, shCode) => fakeBin(`cs-rank-${prCode}-${shCode}`, [
  'case "$1" in watch) exit 0;; esac',
  `case "$*" in *--pr*) echo "comment-sync: pr target exit ${prCode}" >&2; exit ${prCode};; *) echo "comment-sync: shartifact target exit ${shCode}" >&2; exit ${shCode};; esac`,
  'exit 0',
].join('\n'));
const outcomeOf = async (prCode, shCode) => {
  process.env.CHANGE_COMMENT_SYNC_BIN = rankBin(prCode, shCode);
  const p = changePayload(repo, { commentSync: { pr: 'octo/repo#7', shartifact: 'abc123' } });
  const r = await runAsync('change', p);
  dropWorktree(repo, r.result);
  return [r.result.outcome, names(r.calls).filter((c) => c.startsWith('implement')).length];
};
same(await outcomeOf(3, 4), ['comment-sync-failed', 0], 'a local failure (3) with an outage (4): comment-sync-failed, no build');
same(await outcomeOf(4, 3), ['comment-sync-failed', 0], 'an outage (4) with a local failure (3): comment-sync-failed, no build');
same(await outcomeOf(1, 4), ['comments-unread', 0], 'unread (1) with an outage (4): comments-unread, no build');
process.env.CHANGE_COMMENT_SYNC_BIN = csBin;
""")


class ChangeOwnerGapsTests(unittest.TestCase):
    """The owner-gap cases the dropped-asks check-in found missing (each scenario is one run on its own fixture)."""

    def test_adopt_gaps_sign_off_after_a_moved_branch_records_nothing(self):
        run_harness("adopt-gaps-move-signoff", ADOPT_GAPS_MOVE_SIGNOFF_JS)

    def test_adopt_gaps_continue_after_a_moved_branch_records_nothing(self):
        run_harness("adopt-gaps-move-continue", ADOPT_GAPS_MOVE_CONTINUE_JS)

    def test_adopt_gaps_sign_off_after_a_tracked_edit_records_nothing(self):
        run_harness("adopt-gaps-tracked", ADOPT_GAPS_TRACKED_JS)

    def test_adopt_gaps_untracked_verify_cache_does_not_block_continue_or_sign_off(self):
        run_harness("adopt-gaps-cache", ADOPT_GAPS_CACHE_JS)

    def test_adopt_gaps_card_timeout_ends_checkin_failed_with_no_record(self):
        run_harness("adopt-gaps-timeout", ADOPT_GAPS_TIMEOUT_JS)

    def test_continue_note_on_a_gaps_budget_card_reaches_that_brief_only(self):
        run_harness("repair-budget-gaps", REPAIR_BUDGET_GAPS_JS)

    def test_continue_with_no_note_on_a_review_budget_card_adds_no_note_block(self):
        run_harness("repair-budget-review", REPAIR_BUDGET_REVIEW_JS)

    def test_final_outage_card_timeout_re_asks_quietly_and_retry_records_once(self):
        run_harness("change-outage-timeout", CHANGE_OUTAGE_TIMEOUT_JS)

    def test_combined_targets_rank_local_failure_over_unread_over_outage(self):
        run_harness("change-rank", CHANGE_RANK_JS)


class SuiteReceiptTests(unittest.TestCase):
    """AGENT-38: the builder brief tells a builder to run its suites through `suite-receipt` (the brief's text is checked in the change-loop and slices
    scenarios above). These cases run the real helper in a scratch repo, so what the brief promises, a retry that skips what already passed, is shown to hold.
    The full contract (lock, signals, key, parsing, log) is tests/suite-receipt."""

    def setUp(self):
        self.f = SRF.Fixture()
        self.addCleanup(self.f.close)

    def test_a_pass_is_written_down(self):
        self.assertEqual(self.f.run().returncode, 0)
        self.assertEqual(len(self.f.receipts()), 1)
        self.assertEqual(self.f.log()[-1]["outcome"], "pass")

    def test_the_retry_of_an_identical_tree_skips_the_suite(self):
        self.f.run(T3CODE_THREAD_ID="builder-turn-1")
        retry = self.f.run(T3CODE_THREAD_ID="builder-turn-2")
        self.assertIn("HIT", retry.stdout)
        self.assertEqual(self.f.calls(), 1)

    def test_any_change_to_the_tree_voids_the_receipt(self):
        for change in (lambda r: (r / "a.txt").write_text("edited\n"), lambda r: (r / "new.txt").write_text("n\n"), lambda r: (r / "b.txt").unlink()):
            self.f.run()
            before = self.f.calls()
            change(self.f.repo)
            self.assertNotIn("HIT", self.f.run().stdout)
            self.assertEqual(self.f.calls(), before + 1)
            SRF.git(self.f.repo, "checkout", "-q", "--", ".")
            SRF.git(self.f.repo, "clean", "-fdq")

    def test_a_failure_is_never_cached(self):
        fail = ("sh", "-c", "exit 1")
        self.assertEqual(self.f.run(command=fail).returncode, 1)
        self.assertEqual(self.f.run(command=fail).returncode, 1)
        self.assertEqual((self.f.calls(), self.f.receipts()), (2, []))


class T3WorkflowsTests(unittest.TestCase):
    def test_no_workflow_writes_a_model_or_instance_id(self):
        for name in ("change.ts", "merge-gate.ts", "stewards.ts", "vouch.ts", "decision.ts", "coordinator-clear.ts"):
            hits = re.findall(r"""["'`](?:claude|gemini|seat)-[\w.-]*""", workflow_source(name))
            self.assertEqual(hits, [], f"{name} hardcodes {hits}: take the model from ~/.config/agent-harness/seat-models.json")

    def test_workflows_satisfy_t3_runtime_contract_and_js_schedule_parser(self):
        for name in EXPECTED_FILES:
            self.assertTrue((WF_DIR / name).is_file(), f"missing workflow file: {name}")
        data = run_harness("contract", CONTRACT, extra=(json.dumps((*EXPECTED_SCHEDULED, *EXPECTED_SYSTEMD_TIMERS, *EXPECTED_K8S_CRONJOBS, *EXPECTED_T3_TASKS, *EXPECTED_T3_REMINDERS)), json.dumps(REMOVED_STEWARDS), json.dumps(EXPECTED_USER_TIMERS), json.dumps(EXPECTED_T3_TASKS), json.dumps([*EXPECTED_T3_REMINDERS, *OMARCHY_STEWARDS])))
        for name in (*EXPECTED_SCHEDULED, "merge-gate", "change", "vouch", "decision"):
            self.assertIn(name, data["workflows"])
        for name in REMOVED_STEWARDS:
            self.assertNotIn(name, data["workflows"])

    def test_change_runs_every_configured_reviewer_and_fails_closed_without_a_usable_seat_file(self):
        run_harness("reviewers", REVIEWERS)

    def test_change_logs_tokens_and_cost_for_every_agent_stage_and_a_total_per_run(self):
        run_harness("stage-cost", STAGE_COST)

    def test_change_logs_review_stage_verdict_rows(self):
        run_harness("verdict-rows", CHANGE_VERDICT_ROWS)

    def test_change_builds_slices_in_their_own_worktrees_merges_them_and_fails_closed_on_a_conflict(self):
        run_harness("slices", SLICES)

    def test_stage_limits_are_one_table_and_no_call_site_writes_its_own_limit(self):
        run_harness("stage-limits", STAGE_LIMITS)
        for name in ("change.ts", "vouch.ts"):
            code = "\n".join(line for line in workflow_source(name).splitlines() if not line.strip().startswith("//"))
            # a timeout is `timeout: lim.timeout`, never a quoted literal, and no number of minutes is spelled in the code (the slowSuites text takes it from the stage's limit)
            self.assertNotRegex(code, r'timeout: "', name)
            self.assertNotRegex(code, r"[0-9]+ minutes", name)
            self.assertIn("stage-limits.ts", code, name)

    def test_change_resumes_a_run_whose_builder_already_made_its_branch_and_worktree(self):
        run_harness("resume", RESUME)

    def test_change_reads_the_owner_intent_once_and_leaves_worktrees_to_t3(self):
        source = workflow_source("change.ts")
        # the Owner Intent is one const, assigned once, and never written again
        self.assertEqual(len(re.findall(r"\bownerIntentText(: string)?\s*=[^=>]", source)), 1)
        self.assertNotRegex(source, r"\bownerIntentText\s*(\+=|\.concat)")
        self.assertRegex(source, r"const ownerIntentText: string = lock \? lock\.text\.trim\(\) : inlineIntent")
        # no prose verdict parser, and no worktree made or removed by this file
        self.assertNotIn("parseVerdict", source)
        self.assertNotIn("parseCheckin", source)
        code = "\n".join(line for line in source.splitlines() if not line.strip().startswith("//"))
        self.assertNotRegex(code, r"worktree[\"', ]+(add|remove|prune)\b")
        # a reply is read through a schema
        self.assertIn("diff ? DiffReviewReturns : ReviewReturns", source)
        self.assertIn("returns: CheckinReturns", source)
        self.assertRegex(source, r"workspace: \{ type: \"worktree\"")
        # a requirement row is `requirement`, never the banned bare word
        self.assertRegex(source, r"requirement: Schema\.String")

    def test_change_has_no_model_id_and_runs_reviewers_together_with_a_way_back(self):
        source = workflow_source("change.ts")
        self.assertIn('Effect.all(effects, { concurrency: "unbounded" })', source)
        self.assertIn("payload.parallel !== false", source)
        self.assertRegex(source, r"parallel: Schema\.optionalKey\(Schema\.Boolean\)")
        self.assertRegex(source, r"slices: Schema\.optionalKey\(Schema\.Array\(Schema\.Struct\(\{ name: Schema\.String, goal: Schema\.String \}\)\)\)")

    def test_agent_check_intent_is_wired_into_change_and_merge_gate_without_blocking_the_event_loop(self):
        run_harness("intent", INTENT, extra=(str(AGENT_CHECK_DIR),))

    def test_change_intent_gate_revises_while_the_churn_judge_sees_progress_asks_the_owner_and_writes_a_readable_artifact(self):
        run_harness("change-gate", CHANGE_GATE)

    def test_change_keeps_the_plan_in_one_per_run_file_and_retries_unedited_revise(self):
        run_harness("change-plan-file", CHANGE_PLAN_FILE)

    def test_change_r2b_chat_note_cannot_replace_plan_file(self):
        run_harness("change-plan-file-r2b", CHANGE_PLAN_FILE_R2B)

    def test_change_sends_the_owners_revise_back_to_the_planner_and_runs_the_same_gate_again(self):
        run_harness("change-owner-revise", CHANGE_OWNER_REVISE)

    def test_change_takes_its_bar_from_the_repo_and_the_bars_file_and_ends_before_any_agent_when_it_cannot(self):
        run_harness("change-bar", CHANGE_BAR)

    def test_change_shared_paths_escalates_homelab_family_chat_before_build_during_proof_loop_and_on_adopt(self):
        run_harness("change-shared-paths", CHANGE_SHARED_PATHS)

    def test_change_fails_closed_on_vouch_and_unread_owner_comments(self):
        run_harness("change-locks", CHANGE_LOCKS)

    def test_change_checks_in_on_dropped_asks_and_repairs_while_the_churn_judge_sees_progress_with_unique_names(self):
        run_harness("change-loop", CHANGE_LOOP)

    def test_the_check_in_brief_keeps_the_rows_contract_and_pass_rule_without_the_audit_steps(self):
        run_harness("change-checkin-brief", CHANGE_CHECKIN_BRIEF)

    def test_change_and_stewards_carry_no_all_caps_emphasis_word(self):
        for name in ("change.ts", "stewards.ts"):
            source = workflow_source(name)
            hits = [f"{name}:{source.count("\n", 0, m.start()) + 1} {m.group(0)}" for m in re.finditer(r"\b(?:MUST|ONLY)\b", source)]
            self.assertEqual(hits, [], "an all-caps emphasis word: write it in lower case")

    def test_cut_text_marks_a_cut_and_caps_churn_findings_with_a_mark(self):
        run_harness("change-cut-helper", CHANGE_CUT_HELPER)

    def test_change_intent_review_page_summary_and_local_links(self):
        run_harness("change-page-unit", CHANGE_PAGE_UNIT)

    def test_change_intent_review_page_is_written_with_its_summary_and_a_plan_without_one_stops_at_the_owner(self):
        run_harness("change-page-flow", CHANGE_PAGE_FLOW)

    def test_change_marks_and_logs_a_cut_builder_report_and_proof_and_writes_nothing_when_inputs_fit(self):
        run_harness("change-cut", CHANGE_CUT)

    def test_change_marks_and_logs_every_reachable_cut_input_outside_in(self):
        run_harness("change-cut-every-site", CHANGE_CUT_EVERY_SITE)

    def test_workflow_prompts_carry_no_skill_trigger(self):
        # Claude Code's skillOverrides block `$skill` and `/skill` triggers, so a prompt that names one stalls or is refused: prompts spell the method out instead.
        skills = sorted(p.name for p in SKILLS_DIR.iterdir() if p.is_dir())
        self.assertIn("auditing-obligations", skills)
        commands = ("help", "clear", "compact", "model", "review", "init", "loop", "run", "simplify", "code-review", "security-review", "config", "memory", "agents")
        trigger = re.compile(r"(?<![\w./:${-])[$/](?:%s)(?![\w-])" % "|".join(re.escape(n) for n in (*skills, *commands)))
        # the scan can fail: it flags a trigger, and not the path of a skill's script
        self.assertTrue(trigger.search("Use the $auditing-obligations method."))
        self.assertTrue(trigger.search("run /simplify now"))
        self.assertIsNone(trigger.search(".local/share/agent-harness/canonical/skills/auditing-obligations/scripts/check_verdict.py"))
        files = sorted(WF_DIR.glob("*.ts"))
        self.assertEqual(sorted(f.name for f in files), sorted(EXPECTED_FILES))
        for f in files:
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                self.assertIsNone(trigger.search(line), f"{f.name}:{n} carries a skill trigger: {line.strip()[:120]}")

    def test_workflow_code_never_blocks_the_event_loop_on_agent_check(self):
        # T3 runs workflows on the server's single Node event loop: the client and the steps that call it use async execFile, never execFileSync.
        self.assertNotIn("execFileSync", (AGENT_CHECK_DIR / "intent-check.ts").read_text(encoding="utf-8"))
        for name in ("change.ts", "merge-gate.ts"):
            source = workflow_source(name)
            # change.ts: the one helper both checks use (planIntentCheckStep); merge-gate.ts: its check-plan step
            step = source[source.index("const planIntentCheckStep" if name == "change.ts" else '"check-plan"'):]
            step = step[: step.index("\n      );")]
            self.assertIn("Effect.promise", step, f"{name}: check-plan must await the command through Effect.promise")
            self.assertNotIn("execFileSync", step, f"{name}: check-plan must not block the event loop")
        # verify-change is named with a template; a plain "verify-change" would match the comment above capture-proof instead
        source = workflow_source("change.ts")
        verify = source[source.index("`verify-change${sfx}`"):]
        verify = verify[: verify.index("\n      );")]
        self.assertIn("verifyTimeoutMs", verify, "the slice must be the verify-change step")
        self.assertIn("Effect.promise", verify, "change.ts: verify-change must await the command through Effect.promise")
        self.assertNotIn("execFileSync", verify, "change.ts: verify-change must not block the event loop")

    @pruned
    def test_change_tells_the_notify_thread_how_every_run_ended_and_a_lost_notice_never_changes_the_outcome(self):
        run_harness("notify", NOTIFY)

    def test_intent_refusal_edge_cases(self):
        script = r"""
runScenario(async () => {
const { isIntentRefusal } = await import('file://' + path.resolve(wfDir, '../..', 'dot_local/share/agent-harness/agent_check/intent-check.ts'));
const assertEq = (a, b, msg) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`${msg}: got ${JSON.stringify(a)}, want ${JSON.stringify(b)}`); };

// isIntentRefusal catches both blocked and once-mode let-through
assertEq(isIntentRefusal({ outcome: 'blocked', detail: 'dropped' }), true, 'blocked is refusal');
assertEq(isIntentRefusal({ outcome: 'warn', detail: 'let-through' }), true, 'once-mode let-through is refusal');
assertEq(isIntentRefusal({ outcome: 'warn', detail: 'other' }), false, 'non-let-through warn is not refusal');
assertEq(isIntentRefusal({ outcome: 'passed', detail: '' }), false, 'passed is not refusal');
console.log(JSON.stringify({ ok: true }));
});
"""
        run_harness("parse-edge-cases", script)

    def test_plane_item_moves_the_work_item_before_the_build_and_after_the_merge_and_never_stops_a_run(self):
        run_harness("plane", PLANE)

    def test_plane_item_client_never_blocks_the_event_loop(self):
        client = PLANE_CLIENT.read_text(encoding="utf-8")
        self.assertNotIn("execFileSync", client)
        self.assertNotIn("execFileSync", LIFECYCLE.read_text(encoding="utf-8"))
        # (file, where the step's code starts, where it ends): plane-start is a top-level step of the body (4 spaces), merge-gate's Done move is the `moveToDone` helper (6)
        for name, start, end in (("change.ts", r'step\(\s*"plane-start"', "\n    );"), ("change.ts", r'step\(\s*"plane-close"', "\n        );"), ("merge-gate.ts", r"const moveToDone", "\n      );")):
            source = workflow_source(name)
            step = source[re.search(start, source).start():]
            step = step[: step.index(end)]
            self.assertIn("Effect.promise", step, f"{name}: {start} must await the command through Effect.promise")
            self.assertNotIn("execFileSync", step, f"{name}: {start} must not block the event loop")


# AGENT-41 run 3: a full shared-bar change run; prints [agent name, the instance id it dispatched on] for every agent call.
CHANGE_DISPATCH = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
reset();
const tmpRepo = newRepo();
setBar(tmpRepo, 'shared');
const changeRun = await runAsync('change', { name: 'dispatch-proof', project: '/registered/mac/path', projectPath: tmpRepo, goal: 'test goal', branch: 'feat/dispatch-proof', ownerIntent: 'OWNER-INTENT-DISPATCH-PROOF', planeItem: 'WORK-91', liveRequirements: [], verifyCommand: 'git diff --check HEAD && git show --check --format= HEAD' });
if (changeRun.result.outcome !== 'completed') fail(`change workflow failed under strict mock: ${JSON.stringify(changeRun.result)}`);
dropWorktree(tmpRepo, changeRun.result);
console.log(JSON.stringify(changeRun.calls.map((c) => [c.name, c.opts.model ? c.opts.model.instanceId : null])));
});
"""

# The same change run as CHANGE_DISPATCH, for a refusal case. It prints the outcome, the summary and the agent calls made, instead of failing, so a
# test reads the decoded summary (not the escaped JSON inside a failure message) and can assert that no agent call was made (AGENT-41 run 4, #5804).
CHANGE_REFUSAL = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
reset();
const tmpRepo = newRepo();
setBar(tmpRepo, 'shared');
const changeRun = await runAsync('change', { name: 'dispatch-proof', project: '/registered/mac/path', projectPath: tmpRepo, goal: 'test goal', branch: 'feat/dispatch-proof', ownerIntent: 'OWNER-INTENT-DISPATCH-PROOF', planeItem: 'WORK-91', liveRequirements: [], verifyCommand: 'git diff --check HEAD && git show --check --format= HEAD' });
console.log(JSON.stringify({ outcome: changeRun.result.outcome, summary: changeRun.result.summary, calls: changeRun.calls.map((c) => c.name) }));
});
"""


def change_refusal(models, policy=None):
    """Run the change table on `models` under `policy` and return what the run decided: its outcome, its summary and the names of the agent calls
    it made. A refused table makes none."""
    return run_harness("change-refusal", CHANGE_REFUSAL, models=models, policy=policy)


class ChangeDispatchProofTest(unittest.TestCase):
    """AGENT-41 run 3, change level of the dispatch proof (the steward level is in test_t3_workflows_stewards.py). On each adapter harness a
    full shared-bar change run dispatches its planner (explore-and-plan), builder (implement) and reviewers (plan-check, checkin, diff-review)
    on the instance the seat file names, <prefix><seat>. builder_small (a variant of builder) shares the builder instance here.
    change dispatches no lead, computer or scout seat, so those are not covered by this test. Pi is included because the workflow only
    passes the id through; with the pi flag on, each pi-seat-<seat> carries `--name <seat>` in its launchArgs (test_t3_hub, test_pi_flag_on...)."""

    POLICY = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/seats/seats.json"
    SEED = Path(__file__).resolve().parents[2] / "tests/seat-models/fixtures/seat-models.json"
    # agent-name prefix -> the seat it dispatches for; a name not listed here must have no instance id
    RULES = (("explore-and-plan", "planner"), ("implement", "builder"), ("plan-check-", "reviewer"), ("checkin-c1-", "reviewer"),
             ("diff-review-", "reviewer"), ("closeout-review-", "reviewer"))
    # Each seeded reviewer's own route (AGENT-41 run 4, #5804): opus is a Claude reviewer on seat-reviewer; neon is Antigravity on the hand-made route.
    REVIEWER_ROUTES = {"opus": "seat-reviewer", "neon": "antigravity"}

    def test_change_dispatches_each_seat_on_the_instance_the_seat_file_names_for_each_adapter_harness(self):
        policy = json.loads(self.POLICY.read_text(encoding="utf-8"))
        base = json.loads(self.SEED.read_text(encoding="utf-8"))
        # Test-edit (AGENT-41 run 4, Slice 3): codex is not in this prefix loop (it has no prefix; its route is seat-{seat}-codex, lead and builder
        # only). Its dispatch is test_change_dispatches_the_builder_on_its_dedicated_codex_route_and_refuses_it_for_every_other_role below.
        for harness in ("antigravity", "pi"):
            prefix = policy["t3_adapters"][harness]["prefix"]
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as td:
                models = json.loads(json.dumps(base))
                models["planner"] = full_seat(models["planner"], prefix + "planner", harness)
                models["builder"] = full_seat(models["builder"], prefix + "builder", harness)
                models["builder_small"] = full_seat(models["builder_small"], prefix + "builder", harness)
                models["reviewers"] = [full_seat(r, prefix + "reviewer", harness) for r in models["reviewers"]]
                path = Path(td) / "seat-models.json"
                path.write_text(json.dumps(models), encoding="utf-8")
                # AGENT-41 run 4 (amended.md:104): a route is valid only on an enabled adapter, so the positive runs on a scratch policy with it on.
                calls = run_harness("change-dispatch", CHANGE_DISPATCH, models=path, policy=scratch_policy(td, harness))
                dispatched = [(name, iid) for name, iid in calls if iid is not None]
                self.assertGreater(len(dispatched), 0)
                seen = set()
                for name, iid in dispatched:
                    seat = next((s for k, s in self.RULES if name == k or (k.endswith("-") and name.startswith(k))), None)
                    with self.subTest(call=name):
                        self.assertIsNotNone(seat, f"{name} dispatches on {iid} but no seat is listed for it")
                        self.assertEqual(iid, prefix + seat)
                        seen.add(seat)
                self.assertEqual(seen, {"planner", "builder", "reviewer"})
                # Each seeded reviewer dispatched, on this harness's route only: a reviewer that disappears from the run fails here (#5804).
                for who in self.REVIEWER_ROUTES:
                    self.assertEqual({iid for name, iid in dispatched if name.endswith("-" + who)}, {prefix + "reviewer"}, who)
                # Single-fault negatives on the same table, one change each (AGENT-41 run 4, amended.md:104). Each asserts the loader's reason.
                _, option, _ = real_route(harness)
                # The summary is decoded, so each reason is the loader's whole text: the quoted value, the harness name and the allowed values.
                for fault, change, reason in (
                    ("disabled route", None, re.escape("planner points to %splanner, which is not a route" % prefix)),
                    ("effort value not allowed", {"options": [{"id": option, "value": "xhigh"}]},
                     re.escape('planner effort "xhigh" is not allowed on %s (allowed: %s)' % (harness, ", ".join(policy["t3_adapters"][harness]["effort_values"])))),
                    ("effort option missing", {"options": []}, re.escape("planner needs the %s option" % option)),
                ):
                    with self.subTest(fault=fault):
                        bad = json.loads(json.dumps(models))
                        if change is not None:
                            bad["planner"].update(change)
                        bad_path = Path(td) / ("seat-models-%s.json" % fault.replace(" ", "-"))
                        bad_path.write_text(json.dumps(bad), encoding="utf-8")
                        policy_for_fault = None if change is None else scratch_policy(td, harness)
                        refused = change_refusal(bad_path, policy_for_fault)
                        self.assertEqual(refused["outcome"], "config-failed")
                        self.assertEqual(refused["calls"], [])
                        self.assertRegex(refused["summary"], reason)

    def test_change_dispatches_the_builder_on_its_dedicated_codex_route_and_refuses_it_for_every_other_role(self):
        """AGENT-41 run 4, Slice 3 (amended.md: only lead and builder get a dedicated Codex route; a wrong role or a disabled route is refused
        in the readers and in dispatch). With codex enabled, implement (builder) runs on seat-builder-codex and the other roles keep their
        seeded routes (each reviewer on its own: opus on seat-reviewer, neon on antigravity). A planner, builder_small or reviewer pointed at either route refuses the table, and so does the builder route
        while codex is disabled (the shipped policy)."""
        policy = json.loads(self.POLICY.read_text(encoding="utf-8"))
        base = json.loads(self.SEED.read_text(encoding="utf-8"))
        policy["t3_adapters"]["codex"]["enabled"] = True
        base_models = json.loads(json.dumps(base))
        base_models["builder"] = full_seat(base_models["builder"], "seat-builder-codex", "codex")
        base_models["planner"]["instanceId"] = "seat-planner"
        base_models["builder_small"]["instanceId"] = "seat-builder"
        # The reviewers keep their seeded routes (AGENT-41 run 4, #5804): the reviewer loop that put both on seat-reviewer is gone.
        self.assertEqual({r["name"]: r["instanceId"] for r in base_models["reviewers"]}, self.REVIEWER_ROUTES)
        with tempfile.TemporaryDirectory() as td:
            on = Path(td) / "seats-codex-on.json"
            on.write_text(json.dumps(policy), encoding="utf-8")
            path = Path(td) / "seat-models.json"
            path.write_text(json.dumps(base_models), encoding="utf-8")
            calls = run_harness("change-dispatch", CHANGE_DISPATCH, models=path, policy=on)
            dispatched = [(name, iid) for name, iid in calls if iid is not None]
            self.assertIn(("implement", "seat-builder-codex"), dispatched)
            for name, iid in dispatched:
                seat = next((s for k, s in self.RULES if name == k or (k.endswith("-") and name.startswith(k))), None)
                with self.subTest(call=name):
                    self.assertIsNotNone(seat, f"{name} dispatches on {iid} but no seat is listed for it")
                    if seat == "reviewer":
                        # A reviewer dispatch is compared with its own seeded route, not with a shared one.
                        who = next((n for n in self.REVIEWER_ROUTES if name.endswith("-" + n)), None)
                        self.assertIsNotNone(who, f"{name} is not a dispatch for a seeded reviewer")
                        expected = self.REVIEWER_ROUTES[who]
                    else:
                        expected = "seat-builder-codex" if seat == "builder" else "seat-" + seat
                    self.assertEqual(iid, expected)
            # The full expected set: the planner on its seat, and each seeded reviewer dispatched on its own route and nowhere else. A reviewer
            # that disappears from the run fails here (AGENT-41 run 4, #5804).
            self.assertIn(("explore-and-plan", "seat-planner"), dispatched)
            for who, route in self.REVIEWER_ROUTES.items():
                self.assertEqual({iid for name, iid in dispatched if name.endswith("-" + who)}, {route}, who)
            for role, bad in (("planner", "seat-builder-codex"), ("builder_small", "seat-builder-codex"),
                              ("planner", "seat-lead-codex")):
                with self.subTest(role=role, instance=bad), tempfile.TemporaryDirectory() as td2:
                    wrong = json.loads(json.dumps(base_models))
                    wrong[role]["instanceId"] = bad
                    refused = Path(td2) / "seat-models.json"
                    refused.write_text(json.dumps(wrong), encoding="utf-8")
                    refused_run = change_refusal(refused, on)
                    self.assertEqual(refused_run["outcome"], "config-failed")
                    self.assertEqual(refused_run["calls"], [])
                    self.assertRegex(refused_run["summary"], "the dedicated .* route; only .* may use it")
            # Single-fault negatives on the valid codex builder (AGENT-41 run 4, amended.md:104): one change each, the loader's reason asserted.
            for fault, change, reason in (
                ("model not listed", {"model": "claude-haiku-5-5"}, re.escape("is not a current codex model")),
                ("effort value not allowed", {"options": [{"id": "reasoningEffort", "value": "ultrathink"}]},
                 re.escape('builder effort "ultrathink" is not allowed on codex (allowed: %s)' % ", ".join(policy["t3_adapters"]["codex"]["effort_values"]))),
                ("effort option missing", {"options": [{"id": "effort", "value": "high"}]}, re.escape("builder needs the reasoningEffort option")),
            ):
                with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td4:
                    bad = json.loads(json.dumps(base_models))
                    bad["builder"].update(change)
                    bad_path = Path(td4) / "seat-models.json"
                    bad_path.write_text(json.dumps(bad), encoding="utf-8")
                    refused_fault = change_refusal(bad_path, on)
                    self.assertEqual(refused_fault["outcome"], "config-failed")
                    self.assertEqual(refused_fault["calls"], [])
                    self.assertRegex(refused_fault["summary"], reason)
            with tempfile.TemporaryDirectory() as td3:
                off = Path(td3) / "seat-models.json"
                off.write_text(json.dumps(base_models), encoding="utf-8")
                refused_off = change_refusal(off, None)
                self.assertEqual(refused_off["outcome"], "config-failed")
                self.assertEqual(refused_off["calls"], [])
                self.assertRegex(refused_off["summary"], "which is not a route")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
