#!/usr/bin/env python3

"""Watchdog crash, routing and journal compatibility checks.
"""
from __future__ import annotations

import os
import unittest

import node_worker  # noqa: E402
from harness_lib import WATCHDOG, WATCHDOG_SETUP, WATCHDOG_END, run_harness, workflow_source  # noqa: E402


class T3WorkflowsTests(unittest.TestCase):
    # 35 s alone, one Node run of the whole watchdog scenario. CI's fast job sets FAST_LANE_SKIP_WATCHDOG=1 and skips it (dotfiles#1941); the full lane (scripts/ci-par.py, CRASH_ID) and a
    # direct run leave it unset and run it, and a PR that changes the watchdog's files runs it in its own ci.yml step.
    @unittest.skipIf(os.environ.get("FAST_LANE_SKIP_WATCHDOG") == "1", "runs in the full lane and on a PR that changes the watchdog's files, not in the fast job")
    def test_watchdog_is_crash_aware_and_logs_every_scan_first(self):
        run_harness("watchdog", WATCHDOG)

    def test_a_clean_scan_never_sends_or_asks(self):
        run_harness("watchdog-silence", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
for (const host of ['omarchy', 'agent-host', 'agent-host']) {
  process.env.STEWARD_HOSTNAME = host;
  const {result} = await runAsync(WD, {});
  same([result.outcome, result.candidateCount], ['healthy', 0], host);
}
same([asks.length, sends().length - before], [0, 0], 'no cards and no Coordinator wakes');
same(wdRows().filter(r => r.action === 'watchdog-delivery').length, 0, 'no attempted delivery');
""" + WATCHDOG_END)

    def test_late_errors_split_lines_and_rotated_traces(self):
        run_harness("watchdog-stream", WATCHDOG_SETUP + r"""
reset();
const wide = '🦊'.repeat(20000);
writeJsonl(acLog, [{utc: iso(1000), action: wide, outcome: 'error'}, {utc: iso(3 * HOUR), outcome: 'error'}]);
fs.appendFileSync(acLog, JSON.stringify({utc: iso(2000), outcome: 'error-let-through'}).replace('error', '\\u0065rror'));
const defect = span(defectFailure, 1000, {attributes: {wide}}).replace('Failure', '\\u0046ailure');
fs.writeFileSync(tracePath, span(okExit, 1000) + defect.slice(0, -4));
await runAsync(WD, {});
same([scans().at(-1).agentCheckErrors, scans().at(-1).traceErrors], [2, 0], 'late error, incomplete trace');
fs.appendFileSync(tracePath, defect.slice(-4));
fs.renameSync(tracePath, tracePath + '.1');
fs.writeFileSync(tracePath, span(okExit, 1000));
await runAsync(WD, {});
same(scans().at(-1).traceErrors, 1, 'completed rotated defect');
await runAsync(WD, {});
same(scans().at(-1).traceErrors, 0, 'one notice');
""" + WATCHDOG_END)

    def test_failed_log_stream_keeps_failure_for_retry(self):
        run_harness("watchdog-read-retry", r"""
runScenario(async () => {
  const {scanWorkflowFailures} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  const alerted = {rows:{}, failures:{}};
  const utc = new Date().toISOString();
  async function* notices(interrupted) {
    yield {workflow:'change',stage:'ask-owner',outcome:'notify-failed',run:'missing',utc};
    if (interrupted) throw Error('late read error');
  }
  const reports = [];
  for (const interrupted of [true, false, false]) {
    const found = {workflowFailures:0, notifyFailures:0, stuck:[], details:[]};
    try {
      await scanWorkflowFailures(notices(interrupted), 0, alerted, found);
      if (interrupted) fail('lost read error');
    } catch (err) {
      if (!interrupted || err.message !== 'late read error') throw err;
    }
    reports.push([found.workflowFailures, found.notifyFailures, found.stuck.length, found.details.length]);
  }
  same(reports, [[0,0,0,0], [1,1,1,1], [0,0,0,0]], 'only the first complete scan reports the lost notice');
  console.log(JSON.stringify({ok:true}));
});
""")

    def test_inactive_history_does_not_cost_a_full_table_read(self):
        run_harness("watchdog-pages", WATCHDOG_SETUP + r"""
const {ORPHAN_SUBAGENTS_SQL, LEADS_SQL, dueLeads} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const file = path.join(tmpRoot, 'reminder-history.sqlite');
const sql = (text) => execFileSync('sqlite3', ['-readonly', '-bail', file], {input:text, encoding:'utf8'});
const helpers = 'orchestration_v2_projection_subagents', threads = 'orchestration_v2_projection_threads';
const active = {
  threads: [{id:'due'}, {id:'assigned'}],
  runs: ['due','assigned'].map(thread => ({id:'run-'+thread, thread, done:true, status:'completed'})),
  messages: [{id:'brief',thread:'due',role:'user',text:'Seat: Lead',at:Date.now()-2*HOUR}],
  subagents: [{id:'orphan',thread:'absent',status:'running',ago:120}],
};
makeT3Db(file, active);
const queries = [ORPHAN_SUBAGENTS_SQL(30), LEADS_SQL(iso(0), iso(60000), new Set(['assigned']))];
const reminders = () => {
  const [helpers, leads] = queries.map(q => JSON.parse(sql('.mode json\n' + q) || '[]'));
  return [helpers.filter(h => h.child_open).map(h => h.subagent_id),
    dueLeads(leads, {}, Date.now()+HOUR).remind.map(r => r.threadId).sort()];
};
const expected = [['orphan'], ['assigned','due']];
same(reminders(), expected, 'active reminders');
const history = Array.from({length:80}, (_,i) => 'done-'+i);
const wide = 'x'.repeat(5000);
makeT3Db(file, {
  ...active,
  threads: active.threads.concat(history.map(id => ({id, payload:{settledAt:iso(0), output:wide}}))),
  subagents: active.subagents.concat(history.map(id => ({id, thread:id, status:'completed', origin:wide}))),
});
// Give the harness database the indexes T3 uses, including the columns absent from its minimal schema.
const indexes = execFileSync('sqlite3', ['-readonly', t3MadeDb(),
  "SELECT sql || ';' FROM sqlite_schema WHERE name IN ('orchestration_v2_projection_subagents_settled_idx','orchestration_v2_projection_threads_project_settled_idx','orchestration_v2_projection_threads_active_shell_idx')"], {encoding:'utf8'});
execFileSync('sqlite3', ['-bail', file], {input:`
ALTER TABLE ${helpers} ADD COLUMN completion_delivery_state TEXT;
ALTER TABLE ${helpers} ADD COLUMN run_id TEXT;
ALTER TABLE ${threads} ADD COLUMN project_id TEXT;
${indexes}`});
const misses = query => {
  const result = sql('.stats on\n' + query);
  const match = /Page cache misses:\s+(\d+)/.exec(result);
  if (!match) fail(result);
  return Number(match[1]);
};
same(reminders(), expected, 'same reminders among inactive records');
for (const [i,table] of [helpers, threads].entries()) {
  const scan = misses('SELECT sum(length(updated_at)) FROM ' + table + ' NOT INDEXED;');
  const actual = misses(queries[i]);
  if (actual >= scan) fail(table + ' read ' + actual + ' pages vs ' + scan + ' for the whole table');
}
""" + WATCHDOG_END)

    def test_raise_faults_reports_only_new_or_rearmed_keys(self):
        run_harness("watchdog-raise-faults", r"""
const {raiseFaults} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const alerted = {}, a = 'chat|run-a', b = 'chat|run-b';
const observe = (...keys) => raiseFaults(alerted, new Map(keys.map(key => [key,'stalled '+key])));
same(observe(a), ['stalled '+a], 'new key');
same(observe(a), [], 'unchanged key');
same(observe(a,b), ['stalled '+b], 'another run on the same thread');
same(observe(b), [], 'clearing a key raises nothing');
same(observe(a,b), ['stalled '+a], 'only the cleared key fires again');
console.log(JSON.stringify({ok:true}));
""")

    def test_a_lasting_read_error_is_told_once_until_a_good_read(self):
        run_harness("watchdog-source-errors", r"""
runScenario(async () => {
  const {watchdogPaths} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
  setSendMode('ok');
  process.env.COORDINATOR_STATE_FILE = path.join(tmpRoot, 'STATE.md');
  const paths = watchdogPaths('');
  const ownerHoldsPath = path.join(path.dirname(paths.alertedPath), 'owner-holds.jsonl');
  fs.mkdirSync(path.dirname(ownerHoldsPath), {recursive:true});
  const scan = async (ongoing, why, ...sources) => {
    const found = await scanAndTell(Date.now());
    const told = found.details.filter(d => d.startsWith('source-error ')).length;
    same([found.sourceErrors, told, found.ongoingSourceErrors], [sources.length, sources.length, ongoing], why);
    const lines = found.stuck.map(line => /^the watchdog cannot read a source, so .*?: (\S+?):? /.exec(line)?.[1]).filter(Boolean);
    same(lines, sources, why+': what the Coordinator is told');
  };
  await scan(0, 'missing files are no error');
  fs.mkdirSync(ownerHoldsPath);
  await scan(1, 'unreadable owner holds', 'owner');
  await scan(1, 'the same error again');
  fs.mkdirSync(paths.stateFile);
  await scan(2, 'a second source is new, and does not clear the first', 'coordinator');
  fs.rmSync(ownerHoldsPath, {recursive:true});
  fs.writeFileSync(ownerHoldsPath, '');
  await scan(1, 'a good read clears only its own source');
  fs.rmSync(ownerHoldsPath);
  fs.mkdirSync(ownerHoldsPath);
  await scan(2, 'and the next failure is told again', 'owner');
  console.log(JSON.stringify({ok:true}));
});
""")

    def test_a_review_going_in_circles_is_flagged_once_per_episode_and_clears_on_progress(self):
        run_harness("watchdog-circles", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const logFile = path.join(tmpState, 'coordinator/actions.jsonl');
const now = Date.now();
const row = (over = {}) => ({ts: new Date(now).toISOString(), action:'review', stage:'circles', outcome:'churn', source:'links', run:'r1', repo:'o/r', pr:7, round:2, reason:'reviewer linked unfixed 1-a-1', ...over});
writeJsonl(logFile, [
  row(),
  row({pr:8, run:'r8a', round:2}),
  row({pr:8, run:'r8b', round:3, outcome:'progress', source:'none', reason:'no stopping findings'}),
  row({run:'r3', stage:'result'}),
  row({pr:9, run:'r4', ts:new Date(now - 86400000).toISOString()}),
]);
const {result} = await runAsync(WD, {});
const line = 'going in circles (links): o/r#7, review round 2: reviewer linked unfixed 1-a-1';
same(script.journal['scan-recent-logs'].stuck, [line], 'one line for PR 7; recovered PR 8 and old PR 9 stay silent');
same([result.outcome, asks.length, scans().pop().churnAlerts], ['told', 0, 1], 'no card');
same(sends().filter(s => s.stdin.includes(line)).map(s => s.args[2]), ['coord-thread'], 'one message');
fs.appendFileSync(logFile, JSON.stringify(row({run:'r5', round:3, source:'model', reason:'a mistake from an earlier round survived repair (score 0.91)'})) + '\n');
await runAsync(WD, {});
same([sends().filter(s => s.stdin.includes('o/r#7')).length, scans().pop().churnAlerts], [1, 0], 'same stall episode is not flagged again');
fs.appendFileSync(logFile, JSON.stringify(row({run:'r6', round:4, ts:new Date(now + 1000).toISOString(), outcome:'progress', source:'none', reason:'no stopping findings'})) + '\n');
await runAsync(WD, {});
same(scans().pop().churnAlerts, 0, 'progress clears without alerting');
fs.appendFileSync(logFile, JSON.stringify(row({run:'r7', round:6, ts:new Date(now + 2000).toISOString(), source:'model', reason:'a mistake from an earlier round survived repair (score 0.94)'})) + '\n');
await runAsync(WD, {});
same([sends().filter(s => s.stdin.includes('o/r#7')).length, scans().pop().churnAlerts], [2, 1], 'a new stall episode alerts once');
fs.appendFileSync(logFile, JSON.stringify(row({run:'r8', round:7, ts:new Date(now + 3000).toISOString(), outcome:'progress', source:'none', reason:'no stopping findings'})) + '\n');
fs.appendFileSync(logFile, JSON.stringify(row({run:'r9', round:9, ts:new Date(now + 4000).toISOString(), source:'links', reason:'reviewer linked unfixed 8-a-1'})) + '\n');
await runAsync(WD, {});
same([sends().filter(s => s.stdin.includes('o/r#7')).length, scans().pop().churnAlerts], [3, 1], 'same-window recovery then new stall alerts once');
await runAsync(WD, {});
same(scans().pop().churnAlerts, 0, 'and stays silent on the next scan');
// Missed scan: progress happened 20 min ago (outside the 12-min cutoff) and a new stall happened 1 min ago -> must still clear and alert once.
const later = now + 25 * 60_000;
process.env.WATCHDOG_NOW = String(later);
fs.appendFileSync(logFile, JSON.stringify(row({run:'r10', round:10, ts:new Date(now + 5 * 60_000).toISOString(), outcome:'progress', source:'none', reason:'no stopping findings'})) + '\n');
fs.appendFileSync(logFile, JSON.stringify(row({run:'r11', round:12, ts:new Date(later - 60_000).toISOString(), source:'links', reason:'reviewer linked unfixed 11-a-1'})) + '\n');
await runAsync(WD, {});
same([sends().filter(s => s.stdin.includes('o/r#7')).length, scans().pop().churnAlerts], [4, 1], 'missed scan after progress still clears old episode so new stall alerts once');
// Next scan with no new progress or churn must NOT be cleared by the older progress row.
process.env.WATCHDOG_NOW = String(later + 10 * 60_000);
await runAsync(WD, {});
fs.appendFileSync(logFile, JSON.stringify(row({run:'r12', round:13, ts:new Date(later + 11 * 60_000).toISOString(), source:'links', reason:'still same stall'})) + '\n');
process.env.WATCHDOG_NOW = String(later + 12 * 60_000);
await runAsync(WD, {});
same([sends().filter(s => s.stdin.includes('o/r#7')).length, scans().pop().churnAlerts], [4, 0], 'old progress before latest alert does not clear active stall');
""" + WATCHDOG_END)

    def test_review_circles_route_to_open_lead_with_rule_and_never_wake_closed_chat(self):
        run_harness("watchdog-circles-lead", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const db = path.join(tmpRoot, 't3.sqlite');
process.env.WATCHDOG_T3_DB = db;
process.env.ASK_OWNER_T3_DB = db;
const sql = text => execFileSync('sqlite3', ['-bail', db, text]);
sql(`
CREATE TABLE transcript(kind TEXT, event TEXT);
CREATE VIEW workflow_runs AS SELECT event->>'$.id' run_id, 'review' workflow, event->>'$.request' input_json FROM transcript WHERE kind='review';
CREATE VIEW orchestration_v2_projection_threads AS SELECT event->>'$.id' thread_id, event->>'$.archivedAt' archived_at, event->>'$.deletedAt' deleted_at, coalesce(event->>'$.payload','{}') payload_json FROM transcript WHERE kind='thread';
CREATE VIEW orchestration_v2_projection_messages AS SELECT event->>'$.thread' thread_id, event->>'$.role' role, event payload_json FROM transcript WHERE kind='message';
`);
const ev = (kind, obj) => sql("INSERT INTO transcript VALUES('" + kind + "','" + JSON.stringify(obj).replaceAll("'", "''") + "')");
ev('review', {id: 'r-open', request: {notifyThreadId: 'mcp:open-lead'}});
ev('review', {id: 'r-settled', request: {notifyThreadId: 'mcp:settled-lead'}});
ev('review', {id: 'r-archived', request: {notifyThreadId: 'mcp:archived-lead'}});
ev('review', {id: 'r-deleted', request: {notifyThreadId: 'mcp:deleted-lead'}});
ev('review', {id: 'r-missing', request: {}});
ev('thread', {id: 'mcp:open-lead'});
ev('thread', {id: 'mcp:settled-lead', payload: JSON.stringify({settledAt: '2026-12-26T00:00:00Z'})});
ev('thread', {id: 'mcp:archived-lead', archivedAt: '2026-12-26T00:00:00Z'});
ev('thread', {id: 'mcp:deleted-lead', deletedAt: '2026-12-26T00:00:00Z'});
const logFile = path.join(tmpState, 'coordinator/actions.jsonl');
const now = Date.now();
const row = (over = {}) => ({ts: new Date(now).toISOString(), action:'review', stage:'circles', outcome:'churn', source:'links', repo:'o/r', round:2, reason:'reviewer linked unfixed 1-a-1', ...over});
writeJsonl(logFile, [
  row({pr:10, run:'r-open'}),
  row({pr:11, run:'r-settled'}),
  row({pr:12, run:'r-archived'}),
  row({pr:13, run:'r-deleted'}),
  row({pr:14, run:'r-missing'}),
]);
await runAsync(WD, {});
same(decodeReply(stepReturns['scan-recent-logs'], script.journal['scan-recent-logs'], 'scan').circlesToTell[0].at, now, 'T3 keeps the time of the review in the saved scan');
const allSends = sends();
const leadSends = allSends.filter(s => s.args[2] === 'mcp:open-lead');
const coordSends = allSends.filter(s => s.args[2] === 'coord-thread');
same(leadSends.length, 1, 'open lead gets its own circle alert');
same(/o\/r#10.*Rule: one last recheck, then cut or stop\./s.test(leadSends[0].stdin), true, 'lead alert includes the stop rule');
same(leadSends[0].stdin.split('\n').slice(-2), ['Job: as mcp:open-lead at ' + new Date(now).toISOString(), 'Seat: as mcp:open-lead'], 'the job the lead had at that review');
same(allSends.filter(s => ['mcp:settled-lead', 'mcp:archived-lead', 'mcp:deleted-lead'].includes(s.args[2])), [], 'closed chats are never woken');
same(coordSends.length, 1, 'Coordinator gets one combined message for closed/missing leads only');
same(coordSends[0].full.includes('\nJob: '), true, 'the Coordinator message has its job line too');
same(coordSends[0].stdin.includes('o/r#10'), false, 'Coordinator does not get the open lead alert');
for (const pr of ['o/r#11', 'o/r#12', 'o/r#13', 'o/r#14']) same(coordSends[0].stdin.includes(pr), true, 'Coordinator gets ' + pr);

// Outage test: both lead and Coordinator sends fail; warning stays in untold and is delivered on the next scan once T3 recovers.
setSendMode('fail');
ev('review', {id: 'r-outage', request: {notifyThreadId: 'mcp:open-lead'}});
fs.appendFileSync(logFile, JSON.stringify(row({pr:15, run:'r-outage'})) + '\n');
await runAsync(WD, {});
setSendMode('ok');
const failed = sends().length;
await runAsync(WD, {});
const afterRecover = sends().slice(failed).filter(s => s.stdin.includes('o/r#15') && s.args[2] === 'coord-thread');
same(afterRecover.length, 1, 'warning survives a full delivery outage via untold and delivers on recovery');
""" + WATCHDOG_END)

    def test_workflow_list_queries_only_needed_runs_within_five_seconds_and_keeps_waiting_runs(self):
        run_harness("watchdog-workflow-list-filtered", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.WATCHDOG_T3_LIST_FILE = '';
const now = new Date('2026-12-25T19:00:00Z').getTime();
process.env.WATCHDOG_NOW = String(now);
const due = new Date(now - 90 * 60_000);
const hh = String(due.getHours()).padStart(2, '0'), mm = String(due.getMinutes()).padStart(2, '0');
const liveApprovals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.writeFileSync(liveApprovals, `schedules:\n  watchdog-hourly:\n    kind: t3-workflow\n    schedule: "every 10 minutes"\n    enabled: true\n    hosts: [agent-host]\n    approved_by: owner\n    approved_at: "2026-12-20"\n  steward-audit:\n    kind: t3-workflow\n    schedule: "daily ${hh}:${mm}"\n    enabled: true\n    hosts: [agent-host]\n    approved_by: owner\n    approved_at: "2026-12-20"\n`);
process.env.STEWARD_HOSTNAME = 'agent-host';
writeJsonl(wfLog, [{utc: new Date(now - 24 * 3600_000).toISOString(), workflow: 'steward-audit', outcome: 'ok'}]);
const callsFile = path.join(tmpRoot, 't3-list-calls.log');
const waitingFile = path.join(tmpRoot, 't3-waiting.json');
const waitingRun = JSON.stringify([{runId: 'wait-old-1', workflow: 'steward-audit', status: 'waiting', title: `steward-audit trigger:steward-audit/daily:${hh}:${mm}:all:1`, startedAt: new Date(now - 85 * 60_000).toISOString()}]);
const failedRun = JSON.stringify([{runId: 'fail-recent-1', workflow: 'review', status: 'failed', pauses: 0, detail: 'boom', startedAt: new Date(now - 60_000).toISOString()}]);
fs.writeFileSync(waitingFile, waitingRun);
process.env.WATCHDOG_T3_BIN = fakeBin('t3-filtered', `echo "$*" >> "${callsFile}"
case "$*" in
  "workflow list --status running --json") printf '[]\n' ;;
  "workflow list --status waiting --json") cat "${waitingFile}"; printf '\n' ;;
  "workflow list --status paused --json") printf '%s\n' '${failedRun}' ;;
  "workflow list --limit 50 --json") printf '%s\n' '${failedRun}' ;;
  *) echo "unexpected args: $*" >&2; exit 9 ;;
esac`);
const {result} = await runAsync(WD, {});
const recordedCalls = fs.readFileSync(callsFile, 'utf8').trim().split('\n').sort();
same(recordedCalls, [
  'workflow list --limit 50 --json',
  'workflow list --status paused --json',
  'workflow list --status running --json',
  'workflow list --status waiting --json',
], 'only targeted --status and --limit queries run');
same(timers.all.map((t) => t.ms), [5000, 5000, 5000, 5000], 'keeps the 5 s timeout');
const scan = scans().pop();
same([result.outcome, scan.crashedRuns, scan.missedWakes], ['told', 1, 0], 'failed run deduplicated across queries and waiting daily run prevents missed wake');
// Removing the waiting run must now trigger a missed wake for steward-audit, proving the waiting query was what prevented it.
fs.writeFileSync(waitingFile, '[]');
await runAsync(WD, {});
same(scans().pop().missedWakes, 1, 'removing the waiting run produces a missed wake');
""" + WATCHDOG_END)

    def test_distinct_private_failure_details_are_two_logged_faults(self):
        run_harness("watchdog-private-failures", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
const failure = {workflow:'change',stage:'end',outcome:'turn-failed',utc:iso(1000)};
writeJsonl(wfLog, [{...failure,detail:'private-first'}]);
same((await runAsync(WD, {})).result.outcome, 'info-logged', 'first failure is logged');
const firstScan = script.journal['scan-recent-logs'];
fs.appendFileSync(wfLog, JSON.stringify({...failure,detail:'private-second'})+'\n');
same((await runAsync(WD, {})).result.outcome, 'info-logged', 'a different failure is logged too');
same(scans().map(r => r.workflowFailures), [1,1], 'each failure counted once');
same([asks.length,sends().length-before], [0,0], 'no card and no notice');
const scan = script.journal['scan-recent-logs'];
const output = [firstScan,scan,logRows().filter(r => r.workflow === WD),sends().slice(before)];
same(JSON.stringify(output).includes('private-'), false, 'watchdog output excludes private details');

const later = Date.now() + 3*HOUR;
fs.appendFileSync(wfLog, JSON.stringify({...failure,utc:new Date(later).toISOString(),detail:'private-second'})+'\n');
same((await watchdogMod.scanCandidates(later)).workflowFailures, 1, 'the failure counts again after it re-arms');
""" + WATCHDOG_END)

    def test_changed_failed_run_is_told_again_without_exposing_detail(self):
        run_harness("watchdog-changed-run", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
const tick = async detail => {
  fs.writeFileSync(t3ListFile, JSON.stringify([{runId:'aa11bb22cc33',workflow:'change',status:'failed',pauses:1,detail}]));
  same((await runAsync(WD, {})).result.outcome, 'told', 'new run state is told');
  return script.journal['scan-recent-logs'];
};
const a = await tick('private-first'), b = await tick('private-second');
same([a.details,b.details], Array(2).fill('run change aa11bb22 is failed'), 'identical public evidence');
same([a.stuck,b.stuck], Array(2).fill(['run change aa11bb22 is failed']), 'each state is told');
same([asks.length,sends().length-before], [0,2], 'one message per state and no card');
same(JSON.stringify([a,b,logRows(),sends().slice(before)]).includes('private-'), false, 'private details stay local');
""" + WATCHDOG_END)

    def test_retired_signals_are_silent(self):
        run_harness("retired-signals", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
writeJsonl(wfLog, [
  ...['a','b'].map(run => ({workflow:'change', run, item:'old', stage:'end', outcome:'plan-failed', utc:iso(HOUR)})),
  {workflow:'vouch', run:'old', stage:'start', file:'old.md', utc:iso(HOUR)},
  ...Array.from({length:7}, () => ({workflow:'vouch', run:'old', stage:'round', outcome:'not-passed', utc:iso(HOUR-1)})),
]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'expired failures and repair rounds');
same([asks.length, sends().length-before], [0,0], 'no card and no wake');
""" + WATCHDOG_END)

    def test_state_saved_by_the_ledger_watchdog_loads_and_nothing_is_missed(self):
        """An upgraded machine: the state file holds every key the ledger checks wrote, and there is no `ledger` and no coordinator checkout."""
        run_harness("old-ledger-state", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.PATH = process.env.PATH.split(':').filter(dir => !fs.existsSync(path.join(dir, 'ledger'))).join(':');
if (fs.existsSync(path.join(os.homedir(), 'git/coordinator'))) fail('a coordinator checkout is in the scratch home');
const now = Date.now(), at = new Date(now-HOUR).toISOString(), item = 'ledger:parser-work';
const old = ['liveness','main-escalation'].map(kind => ({kind, marker:kind, dest:'coord-thread', attempt:1, anchor:'unknown', outcome:'pending', sentAt:now-HOUR, body:'still waiting', items:[item]}));
fs.mkdirSync(opsDir, {recursive:true});
const file = path.join(opsDir, 'watchdog-alerted.json');
fs.writeFileSync(file, JSON.stringify({
  liveness:{[item]:'missing-handoff|abc|coord-thread'}, liveSince:{[item]:at}, mainEscalated:{[item]:at}, liveFalse:{[item]:at},
  holdAnchor:{[item]:String(now-HOUR), 'state:chat-held':String(now-HOUR)},
  sourceErrors:{ledger:at, 'ledger-asks':at, liveness:at, ['thread-read|'+item+'|idle-owner']:at}, deliveries:old,
}));
fs.writeFileSync(process.env.COORDINATOR_STATE_FILE = path.join(tmpRoot, 'STATE.md'), '- **Parked:** `chat-held`');
makeT3Db(t3DbFile, {threads:[{id:'chat-stuck', ago:45.5}], runs:[{id:'run-a', thread:'chat-stuck'}]});
fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  failed  change  change x\n');
const before = sends().length;
const {result} = await runAsync(WD, {});
same([result.outcome, result.candidateCount, asks.length], ['told', 2, 0], 'the scan runs to its end');
const sent = sends().slice(before);
same(sent.length, 1, 'one message');
for (const text of ['run change f0e1d2c3 is failed', 'chat-stuck']) if (!sent[0].stdin.includes(text)) fail('not told: '+text+' in '+sent[0].stdin);
const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
same([saved.sourceErrors, saved.holdAnchor], [{}, {'state:chat-held':String(now-HOUR)}], 'the ledger errors and holds are gone, the STATE.md hold keeps its clock');
same('deliveries' in saved, false, 'the old notices are gone, not sent again');
if (/ledger|liveness/.test(JSON.stringify(scans().pop()))) fail('the scan row still names the ledger');
""" + WATCHDOG_END)

    def test_owner_command_pins_a_state_park_past_its_cap(self):
        run_harness("owner-command", WATCHDOG_SETUP + r"""
reset();
const now = Date.now();
fs.writeFileSync(process.env.COORDINATOR_STATE_FILE = path.join(tmpRoot, 'STATE.md'), '- **Parked:** `mcp:lead`');
writeJsonl(path.join(opsDir, 'owner-holds.jsonl'), [{name: 'mcp:lead', owner_hold: true, parked_at: iso(45*24*HOUR)}]);
const {holdSnapshot, readJsonlRows} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const marks = readJsonlRows(path.join(opsDir, 'owner-holds.jsonl'));
const prior = {'state:mcp:lead':String(now-45*24*HOUR)}, note = fs.readFileSync(process.env.COORDINATOR_STATE_FILE, 'utf8');
same([...holdSnapshot(note, now, prior, marks).threads], ['mcp:lead'], 'no expiry after 45 days');
same([...holdSnapshot(note, now, prior).threads], [], 'the same park without the command has expired');
same((await runAsync(WD, {})).result.candidateCount, 0, 'the scan reads the record');
""" + WATCHDOG_END)

    def test_authoritative_state_holds_and_legacy_spellings(self):
        run_harness("state-owner-park", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-01-01T00:00:00Z'), now = at + 90*86400000;
const prior = {'state:mcp:lead':String(at)};
const held = (note, rows=[]) => [...holdSnapshot(note, now, prior, rows).threads];
for (const heading of ['Owner held', 'Owner-held', 'Owner   held', 'Owner - held']) {
  same(held('- **'+heading+':** `t3:mcp:lead`'), ['mcp:lead'], heading);
}
const record = {name:'mcp:lead', owner_hold:true, parked_at:new Date(at).toISOString()};
same(held('- **Parked:** `mcp:lead`', [record]), ['mcp:lead'], 'named hold survives the agent cap');
same(held('## Held — pending review\n- `mcp:lead`', [{...record, name:'other', thread:'t3:mcp:lead'}]), ['mcp:lead'], 'explicit thread in a held section');
same(held('- **Parked:** `mcp:lead`'), [], 'unmarked state park expires');
same(held('', [record]), [], 'removing the state entry releases it');
same(held('- **Parked:** `mcp:lead`', [{...record, name:'  mcp:lead  '}]), ['mcp:lead'], 'trim legacy names');
same(held('- **Parked:** `mcp:lead`', [{...record, id:'17'}]), [], 'a record with a ledger id is for no thread');
console.log(JSON.stringify({ok:true}));
""")

    def test_state_owner_hold_ends_even_if_the_thread_is_still_mentioned(self):
        run_harness("state-owner-release", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-01-01T00:00:00Z');
const record = {name:'mcp:lead', owner_hold:true, parked_at:new Date(at).toISOString()};
const prior = {'state:mcp:lead':String(at)};
for (const note of ['- **In flight:** `mcp:lead`', '- **Waiting:** `mcp:lead`', '- `mcp:lead` resumed', '## Parked\n## In flight\n- `mcp:lead`']) {
  const released = holdSnapshot(note, at+90*86400000, prior, [record]);
  same([[...released.threads], released.anchors], [[], {'released:state:mcp:lead':String(at+90*86400000)}], 'a mention ends the park: '+note);
}
console.log(JSON.stringify({ok:true}));
""")

    def test_state_owner_record_can_precede_the_first_scan(self):
        run_harness("state-owner-before-scan", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-01-01T00:00:00Z'), hour = 3600000;
const record = {name:'mcp:lead', owner_hold:true, parked_at:new Date(at).toISOString()};
const note = '- Parked: `mcp:lead`';
const scan = (text, hours, prior={}) => holdSnapshot(text, at+hours*hour, prior, [record]);
const first = scan(note, 5/60);
const later = scan(note, 30, first.anchors);
same([...later.threads], ['mcp:lead'], 'owner parked five minutes before the first scan');
same(scan(undefined, 31, later.anchors).anchors, {}, 'an unreadable state file cannot record a release');
const released = scan('', 31, later.anchors);
const idle = scan('', 40, released.anchors);
same(idle.anchors, {'released:state:mcp:lead':String(at+31*hour)}, 'idle scans preserve the original release');
const again = scan(note, 48, idle.anchors);
same([...again.threads], ['mcp:lead'], 'agent park starts a fresh clock');
same([...scan(note, 72, again.anchors).threads], [], 'agent park expires at 24 hours');
for (const [offset, expected] of [[0, []], [1, ['mcp:lead']]]) {
  const mark = {...record, parked_at:new Date(at+31*hour+offset).toISOString()};
  same([...holdSnapshot(note, at+72*hour, again.anchors, [mark]).threads], expected, 'only marks after release count');
}
for (const prose of ['Hold off on restarting', 'Held up by']) {
  same([...scan('- '+prose+' `mcp:lead`', 1).threads], [], 'prose is not a park: '+prose);
}
console.log(JSON.stringify({ok:true}));
""")

    def test_agent_repark_does_not_inherit_an_old_state_owner_hold(self):
        run_harness("state-owner-repark", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-01-01T00:00:00Z'), hour = 3600000;
const note = '- **Parked:** `mcp:lead`';
const record = {thread:'t3:mcp:lead', owner_hold:true, parked_at:new Date(at).toISOString()};
const scan = (text, hours, prior, marks=[record]) => holdSnapshot(text, at+hours*hour, prior, marks);
const first = scan(note, 0, {});
same([...scan(note, 48, first.anchors).threads], ['mcp:lead'], 'owner park has no cap');
const released = scan('', 49, first.anchors);
const next = scan(note, 50, released.anchors);
same([...next.threads], ['mcp:lead'], 'agent gets a fresh clock');
same([...scan(note, 75, next.anchors).threads], [], 'old owner mark cannot extend a later park');
const newMark = {...record, parked_at:new Date(at+51*hour).toISOString()};
same([...scan(note, 75, next.anchors, [newMark,record]).threads], ['mcp:lead'], 'the new park can receive its own owner mark');
console.log(JSON.stringify({ok:true}));
""")

    def test_hold_expiry_and_cleanup(self):
        run_harness("hold-expiry", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-12-19T00:00:00.123Z'), day = 86400000, note = '- **Parked:** `mcp:x`';
const initial = holdSnapshot(note, at, {'retired:item':'1', 'ledger:a':String(at)});
same(initial.anchors, {'state:mcp:x':String(at)}, 'obsolete anchors of any kind pruned');
same([...holdSnapshot(note, at+day-1, initial.anchors).threads], ['mcp:x'], 'an agent park is held until the cap');
same([...holdSnapshot(note, at+day, initial.anchors).threads], [], 'and no longer');
same([...holdSnapshot('- **Owner-held:** `mcp:x`', at+day, initial.anchors).threads], ['mcp:x'], 'an owner park has no cap');
console.log(JSON.stringify({ok:true}));
""")

    def test_red_main_and_receipt_rules(self):
        run_harness("watchdog-main", r"""
const { mainFault, missingReceipts, auditRange } = watchdogMod;
same(auditRange('tip'), [], 'no retroactive range');
same(auditRange('tip', 'saved', 'bad'), ['saved..tip'], 'always resume at the last tip');
same(auditRange('tip', '', 'abcdef0'), ['abcdef0..tip'], 'explicit commit');
same(auditRange('tip', '', '2026-01-01T00:00:00Z'), ['--since=@1767225600', 'tip'], 'explicit date');
same(mainFault('dotfiles: RED  tests failed'), 'dotfiles: RED  tests failed', 'red main');
for (const verdict of ['GREEN','UNTESTED']) same(mainFault('dotfiles: '+verdict), '', verdict);
same(mainFault(''), 'cannot read dotfiles main status', 'unreadable');
same(mainFault('dotfiles: ERROR  cannot read state: gh api failed: HTTP 502'), 'cannot read dotfiles main status: cannot read state: gh api failed: HTTP 502', 'error line reason kept');
same(mainFault('', { timedOut: true }), 'cannot read dotfiles main status: ci-main-status timed out', 'timeout reason kept');
same(mainFault('', { stderr: 'Traceback (most recent call last):\nOSError: no route to host\n', code: 1 }), 'cannot read dotfiles main status: OSError: no route to host', 'stderr reason kept');
same(mainFault('', { stderr: '', code: 127 }), 'cannot read dotfiles main status: ci-main-status exited 127', 'exit code reason kept');

const { stewardState } = globals.__loadHarnessFile('workflow_clients/k8s-stewards.ts');
const k8sNow = Date.parse('2026-12-28T11:25:00Z');
const k8sSpec = { name: 'budget-steward', namespace: 'budget-steward', kind: 'deployment', workload: 'budget-steward' };
const k8sPod = (container) => ({
  items: [
    { kind: 'Deployment', metadata: { name: 'budget-steward' }, spec: { replicas: 1, selector: { matchLabels: { app: 'budget-steward' } } }, status: { readyReplicas: 1 } },
    { kind: 'Pod', metadata: { name: 'budget-steward-0', labels: { app: 'budget-steward' }, creationTimestamp: '2026-12-25T11:00:00Z' },
      status: { phase: 'Running', conditions: [{ type: 'Ready', status: 'True' }], containerStatuses: [{ name: 't3', ready: true, state: { running: {} }, ...container }] } },
  ],
});
const nightly = stewardState(k8sSpec, k8sPod({ restartCount: 3, lastState: { terminated: { exitCode: 0, startedAt: '2026-12-27T11:17:00Z', finishedAt: '2026-12-28T11:19:00Z' } } }), k8sNow);
same([...nightly.faults.keys()], [], 'healthy 24h run ending exit 0 after nightly update is no storm');
const crashing = stewardState(k8sSpec, k8sPod({ restartCount: 3, lastState: { terminated: { exitCode: 1, startedAt: '2026-12-28T11:16:00Z', finishedAt: '2026-12-28T11:19:00Z' } } }), k8sNow);
same([...crashing.faults.keys()], ['budget-steward|restarts'], 'short crashing run still raises storm');
const shortExitZero = stewardState(k8sSpec, k8sPod({ restartCount: 3, lastState: { terminated: { exitCode: 0, startedAt: '2026-12-28T11:18:00Z', finishedAt: '2026-12-28T11:19:00Z' } } }), k8sNow);
same([...shortExitZero.faults.keys()], ['budget-steward|restarts'], 'short exit-0 loop still raises storm');
const longNonZero = stewardState(k8sSpec, k8sPod({ restartCount: 3, lastState: { terminated: { exitCode: 137, startedAt: '2026-12-27T11:17:00Z', finishedAt: '2026-12-28T11:19:00Z' } } }), k8sNow);
same([...longNonZero.faults.keys()], ['budget-steward|restarts'], 'long run ending non-zero still raises storm');
const loopBackoff = stewardState(k8sSpec, k8sPod({ restartCount: 1, state: { waiting: { reason: 'CrashLoopBackOff' } } }), k8sNow);
same([...loopBackoff.faults.keys()], ['budget-steward|restarts'], 'CrashLoopBackOff stays an alarm');
// 29 December 2026: the nightly update ended the container of a pod 37 hours old, and the scan during the restart woke the Coordinator.
const k8sAt = (readySince, now, container = {}, ready = 'False') => {
  const doc = k8sPod({ restartCount: 1, ready: ready === 'True', lastState: { terminated: { exitCode: 0, startedAt: '2026-12-27T22:10:00Z', finishedAt: '2026-12-29T11:18:55Z' } }, ...container });
  doc.items[0].status.readyReplicas = 0;
  doc.items[1].status.conditions = [{ type: 'Ready', status: ready, lastTransitionTime: readySince }];
  return stewardState(k8sSpec, doc, Date.parse(now));
};
const restarting = k8sAt('2026-12-29T11:18:56Z', '2026-12-29T11:19:30Z');
same([...restarting.faults.keys()], [], 'a normal restart inside an old pod is no alarm');
same(restarting.rolling, true, 'and an earlier alarm is neither cleared nor raised by it');
same([...k8sAt('2026-12-29T11:18:56Z', '2026-12-29T11:19:30Z', { lastState: { terminated: { exitCode: 137, startedAt: '2026-12-27T22:10:00Z', finishedAt: '2026-12-29T11:18:55Z' } } }).faults.keys()], [], 'whatever ended it');
same([...k8sAt('2026-12-29T11:21:01Z', '2026-12-29T11:21:02Z', {}, 'True').faults.keys()], [], 'ready again, while the workload still counts 0');
same([...k8sAt('2026-12-29T11:18:56Z', '2026-12-29T11:24:00Z').faults.keys()], ['budget-steward|zero-ready', 'budget-steward|pod'], 'not ready for longer than a restart takes is an alarm');
const two = k8sPod({ restartCount: 0 });
two.items[0].spec.replicas = 2;
two.items[0].status.readyReplicas = 0;
two.items.push(JSON.parse(JSON.stringify(two.items[1])));
[['2026-12-29T11:16:00Z', 0], ['2026-12-29T11:23:00Z', 1]].forEach(([since, i]) => { two.items[i + 1].metadata.name = `budget-steward-${i}`; two.items[i + 1].status.conditions = [{ type: 'Ready', status: 'False', lastTransitionTime: since }]; });
const pair = stewardState(k8sSpec, two, Date.parse('2026-12-29T11:24:00Z'));
same([[...pair.faults.keys()], pair.faults.get('budget-steward|pod')], [['budget-steward|zero-ready', 'budget-steward|pod'], 'budget-steward: budget-steward-0 is Running, not Ready'], 'a pod that went down a minute ago does not excuse the one that has been down for eight');
const single = JSON.parse(JSON.stringify(two));
single.items.pop();
single.items[0].status.readyReplicas = 1;
single.items[1].status.conditions = [{ type: 'Ready', status: 'True', lastTransitionTime: '2026-12-29T11:23:00Z' }];
same([...stewardState(k8sSpec, single, Date.parse('2026-12-29T11:24:00Z')).faults.keys()], ['budget-steward|short'], 'a pod that has just changed does not excuse a replica that was never made');
const crash = { restartCount: 3, lastState: { terminated: { exitCode: 1, startedAt: '2026-12-29T11:17:00Z', finishedAt: '2026-12-29T11:18:55Z' } } };
same([...k8sAt('2026-12-29T11:18:56Z', '2026-12-29T11:19:30Z', crash).faults.keys()], ['budget-steward|restarts'], 'a program that keeps crashing is an alarm at once');
same([...k8sAt('2026-12-29T11:19:20Z', '2026-12-29T11:19:30Z', crash, 'True').faults.keys()], ['budget-steward|restarts'], 'also when it is Ready for a moment in between');
same(missingReceipts(['A','B','C','D'], [
  {action:'land',outcome:'merged',merge_sha:'A'},
  {action:'owner-override',outcome:'approved',merge_sha:'B'},
  {action:'land',outcome:'failed',merge_sha:'C'},
  {action:'owner-override',outcome:'refused',merge_sha:'D'},
]), ['C','D'], 'only successful receipts cover a commit');
console.log(JSON.stringify({ok:true}));
""")

    def test_hourly_merge_audit_against_a_local_remote(self):
        run_harness("watchdog-main-git", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const upstream = newRepo();
const repo = path.join(tmpRoot, 'audit-repo');
execFileSync('git', ['clone', '-q', upstream, repo]);
const git = (...args) => execFileSync('git', ['-C', upstream, ...args], {encoding:'utf8'}).trim();
process.env.STEWARD_CHEZMOI_REPO = repo;
const file = path.join(tmpState, 'coordinator/actions.jsonl');
writeJsonl(file, [null, 'legacy', [], {action:'land',sha:'old'}]);
fs.appendFileSync(file, 'malformed\n' + JSON.stringify({action:'land',outcome:'merged',merge_sha:git('rev-parse','HEAD')}) + '\n{"partial":');
const now = Date.now();
await watchdogMod.scanCandidates(now);
const audits = () => wdRows().filter(r => r.action === 'main-merge-audit');
same(audits().length, 0, 'audit defaults off');
process.env.WATCHDOG_MAIN_MERGE_AUDIT = '1';
const start = git('rev-parse','HEAD');
git('commit','-q','--allow-empty','-m','before activation');
same((await watchdogMod.scanCandidates(now)).main.length, 0, 'unrecorded pre-cutover merge is excluded');
same(audits()[0].checked, 0, 'first tick pins the current tip');
process.env.WATCHDOG_MAIN_MERGE_AUDIT_SINCE = start; // ignored after activation
git('commit','-q','--allow-empty','-m','unrecorded');
same((await watchdogMod.scanCandidates(now+HOUR-1)).main.length, 0, 'not due');
same(audits().length, 1, 'one audit per hour');
process.env.WATCHDOG_NOW = String(now+HOUR);
const sentBefore = sends().length;
const {result} = await runAsync(WD, {});
const notices = sends().slice(sentBefore).map(s => s.stdin);
same([result.outcome, scans().pop().mainAlerts, asks.length, notices.length], ['told', 1, 0, 1], 'an unmatched commit is one message and no card');
if (!notices[0].startsWith('Watchdog: main commit '+git('rev-parse','HEAD')+' has no land or owner override record')) fail(notices[0]);
same(wdRows().filter(r => ['candidates','sent'].includes(r.outcome)).map(r => r.outcome), ['candidates','sent'], 'the scan that found it is on disk before the message goes out');
same(audits().pop().missing, [git('rev-parse','HEAD')], 'full commit logged');
same((await watchdogMod.scanCandidates(now+2*HOUR)).main.length, 0, 'same head never repeats');
reset();
same((await watchdogMod.scanCandidates(now)).main.length, 2, 'explicit SHA is exclusive');
reset();
delete process.env.WATCHDOG_MAIN_MERGE_AUDIT_SINCE;
fs.writeFileSync(path.join(tmpCfg,'agent-harness/watchdog.env'), 'WATCHDOG_MAIN_MERGE_AUDIT_SINCE='+iso(HOUR)+'\n');
same((await watchdogMod.scanCandidates(now)).main.length, 2, 'date includes the covered root and two uncovered commits');
same(audits().pop().checked, 3, 'ISO from watchdog.env');
""" + WATCHDOG_END)

    def test_scan_step_returns_keep_every_new_field_optional(self):
        """A run saved before a change must still resume: every key of `scan-recent-logs` `returns` after the required ones is wrapped in Schema.optionalKey.
        Generic on purpose: a future unwrapped field fails it too."""
        import re

        source = workflow_source("watchdog.ts")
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
        old = ["enabled", "errorsLastHour", "candidateCount", "details"]
        self.assertEqual([k for k, _ in keys[: len(old)]], old, "the required keys are ones that every older saved run has")
        for name, value in keys[len(old) :]:
            self.assertTrue(value.startswith("Schema.optionalKey("), f"{name} must be Schema.optionalKey(...) so an older saved run still decodes")

    def test_paused_run_without_open_question_notifies_and_records_first_seen_while_open_gates_stay_removed(self):
        run_harness("watchdog-paused-runs", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const stalledPath = path.resolve(wfDir, '../.local/share/agent-harness/workflow_clients/stalled-items.ts');
same(fs.existsSync(stalledPath), false, 'stalled-items.ts stays deleted');
const scanMod = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
same('trackGatesNow' in scanMod, false, 'open-gate tracking stays removed from watchdog-scan.ts');
same(typeof scanMod.processOpenItems, 'function', 'paused-run notifier is restored in watchdog-scan.ts');

const showDir = path.join(tmpRoot, 'paused-show');
fs.mkdirSync(showDir, { recursive: true });
const pausedFile = path.join(tmpRoot, 'paused-list.json');
const questionsFile = path.join(tmpRoot, 'questions-list.json');
fs.writeFileSync(questionsFile, '[]');
process.env.WATCHDOG_T3_PAUSED_LIST_FILE = pausedFile;
process.env.WATCHDOG_T3_QUESTIONS_FILE = questionsFile;
process.env.WATCHDOG_T3_BIN = fakeBin('t3-paused', [
  'case "$1 $2" in',
  `  "workflow show") f='${showDir}'/"$3".json; if [ -f "$f" ]; then cat "$f"; else echo "Workflow run $3 was not found." >&2; exit 1; fi ;;`,
  `  "thread show") echo '{"thread":{"settled":false,"archived":false}}' ;;`,
  `  "workflow list") echo '[]' ;;`,
  '  *) exit 9 ;;',
  'esac',
].join('\n'));

const now = Date.now();
process.env.WATCHDOG_NOW = String(now);
writeJsonl(wfLog, [{ utc: new Date(now - 1000).toISOString(), workflow: 'change', run: 'ask-run', stage: 'ask-owner', outcome: 'ask-notified', ask: 'approve-plan', notified: true }]);
fs.writeFileSync(path.join(showDir, 'run-no-q.json'), JSON.stringify({
  run: { id: 'run-no-q', workflow: 'change', status: 'paused', endedAt: null },
  steps: [{ name: 'agent implement', status: 'paused', attempts: 2, detail: 'Timeout contacting model' }],
}));
fs.writeFileSync(path.join(showDir, 'run-open-q.json'), JSON.stringify({
  run: { id: 'run-open-q', workflow: 'change', status: 'paused', endedAt: null },
  steps: [{ name: 'approve-plan', status: 'paused', attempts: 1, detail: 'approve-plan' }],
}));
fs.writeFileSync(pausedFile, JSON.stringify([
  { runId: 'run-no-q', workflow: 'change', status: 'paused', pauses: 1, detail: 'agent implement' },
  { runId: 'run-open-q', workflow: 'change', status: 'paused', pauses: 1, detail: 'approve-plan' },
]));

const before = sends().length;
const { result } = await runAsync(WD, {});
same([result.outcome, scans().pop().crashedRuns], ['healthy', 0], 'paused runs are not counted as crashedRuns');
const items = JSON.parse(fs.readFileSync(path.join(opsDir, 'open-items.json'), 'utf8')).items;
same(Object.keys(items), ['run-no-q:agent-implement'], 'only paused run without an open question is tracked (and no open-gate entries)');
same(items['run-no-q:agent-implement'].kind, 'paused-run', 'tracked entry is paused-run');
same(items['run-no-q:agent-implement'].firstSeen, new Date(now).toISOString(), 'firstSeen timestamp is recorded');
const coordNotices = sends().slice(before).filter(s => s.args[2] === 'coord-thread' && s.stdin.includes('Run: change run-no-q'));
same(coordNotices.length, 1, 'paused workflow run without an open question notifies Coordinator');
same(sends().slice(before).filter(s => s.stdin.includes('run-open-q')).length, 0, 'paused run waiting on an unanswered question is not notified');
const leadRun = { runId: 'lead-paused', workflow: 'change', status: 'paused', pauses: 1, detail: 'agent implement', startedAt: '2026-12-01T00:00:00.000Z' };
fs.writeFileSync(pausedFile, JSON.stringify([leadRun]));
fs.writeFileSync(path.join(showDir, 'lead-paused.json'), JSON.stringify({
  run: { id: leadRun.runId, workflow: 'change', status: 'paused', endedAt: null },
  steps: [{ name: 'resolve-thread', result: { threadId: 'lead-thread' } }, { name: leadRun.detail, status: 'paused', attempts: 1 }],
}));
for (const [hour, step] of [[0, 'seen'], [1, '1h'], [4, '4h'], [12, '12h'], [24, 'day-1'], [36, 'day-2']]) {
  process.env.WATCHDOG_NOW = String(now + hour * 3600000);
  const start = sends().length;
  await runAsync(WD, {});
  const notes = sends().slice(start).filter(s => s.stdin.includes('lead-paused'));
  same(notes.map(s => s.args[2]).sort(), hour < 4 ? ['lead-thread'] : ['coord-thread', 'lead-thread'], step);
  for (const note of notes) {
    if (hour && !note.stdin.includes('Still open at ' + step)) fail(note.stdin);
    if (note.args[2] === 'lead-thread' && !note.stdin.endsWith('\nJob: as lead-thread at 2026-12-01T00:00:00.000Z\nSeat: as lead-thread')) fail(note.stdin);
    same(note.stdin.includes('decide: resume or cancel'), hour >= 12 && note.args[2] === 'coord-thread', step);
  }
}
""" + WATCHDOG_END)

    def test_workflow_list_transient_timeout_recovers_on_single_retry(self):
        run_harness("watchdog-workflow-list-retry-recovers", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.WATCHDOG_T3_LIST_FILE = '';
const sig = await standInSignal();
const callsFile = path.join(tmpRoot, 't3-retry-calls.log');
const hangFlag = path.join(tmpRoot, 't3-hang-once.flag');
process.env.WATCHDOG_T3_BIN = fakeBin('t3-retry-once', `echo "$*" >> "${callsFile}"
case "$1:$2:$3:$4" in
  "workflow:list:--limit:"*)
    if [ ! -e "${hangFlag}" ]; then
      : > "${hangFlag}"
      ${sig.call}
      exec python3 -I -S -c 'import signal, sys; signal.signal(signal.SIGALRM, lambda *_: sys.exit(0)); signal.alarm(30); signal.pause()'
    fi
    printf '[{"runId":"ok-after-retry","workflow":"vouch","status":"completed"}]\n'
    ;;
  "workflow:list:--status:"*)
    printf '[]\n'
    ;;
  *)
    echo "unexpected args: $*" >&2; exit 9
    ;;
esac`);
const before = sends().length;
const pending = runAsync(WD, {});
await sig.running(pending);
await waitOnlyArmedTimer(5000, pending);
fireTimer(5000);
const { result } = await pending;
sig.close();
const scan = scans().pop();
same([result.outcome, scan.crashedRuns], ['healthy', 0], 'transient timeout recovers on single retry with no crash alert');
same(sends().slice(before).filter((s) => s.stdin.includes('`t3 workflow list` failed')), [], 'no t3 workflow list crash alert sent');
same(timers.all.map((t) => t.ms), [5000, 5000, 5000, 5000, 5000], '4 initial queries plus 1 retry, each with 5000 ms timeout');
const recorded = fs.readFileSync(callsFile, 'utf8').trim().split('\n');
same(recorded.filter((l) => l === 'workflow list --limit 50 --json').length, 2, 'timed-out query retried once');
same(recorded.length, 5, 'only the timed-out query retried');

// Non-timeout errors must still fail closed immediately without retry (even if stderr mentions a timeout).
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.WATCHDOG_T3_LIST_FILE = '';
const errCallsFile = path.join(tmpRoot, 't3-err-calls.log');
process.env.WATCHDOG_T3_BIN = fakeBin('t3-nonzero', `echo "$*" >> "${errCallsFile}"
case "$1:$2:$3:$4" in
  "workflow:list:--limit:"*) echo "upstream timed out after 5000 ms" >&2; exit 3 ;;
  "workflow:list:--status:"*) printf '[]\n' ;;
  *) exit 9 ;;
esac`);
const errBefore = sends().length;
const errRes = await runAsync(WD, {});
same([errRes.result.outcome, scans().pop().crashedRuns], ['told', 1], 'non-zero exit fails closed immediately');
same(fs.readFileSync(errCallsFile, 'utf8').trim().split('\n').filter((l) => l === 'workflow list --limit 50 --json').length, 1, 'non-zero exit is not retried');
same(sends().slice(errBefore).some((s) => s.stdin.includes('a watchdog check does not work: `t3 workflow list` failed')), true, 'non-zero exit alerts Coordinator');
""" + WATCHDOG_END)

    def test_workflow_list_two_consecutive_timeouts_fail_closed(self):
        run_harness("watchdog-workflow-list-retry-exhausted", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.WATCHDOG_T3_LIST_FILE = '';
const sig = await standInSignal();
const callsFile = path.join(tmpRoot, 't3-hang-twice-calls.log');
process.env.WATCHDOG_T3_BIN = fakeBin('t3-hang-twice', `echo "$*" >> "${callsFile}"
case "$1:$2:$3:$4" in
  "workflow:list:--limit:"*)
    ${sig.call}
    exec python3 -I -S -c 'import signal, sys; signal.signal(signal.SIGALRM, lambda *_: sys.exit(0)); signal.alarm(30); signal.pause()'
    ;;
  "workflow:list:--status:"*)
    printf '[]\n'
    ;;
  *)
    echo "unexpected args: $*" >&2; exit 9
    ;;
esac`);
const before = sends().length;
const pending = runAsync(WD, {});
await sig.running(pending);
await waitOnlyArmedTimer(5000, pending);
fireTimer(5000);
await sig.running(pending);
await waitOnlyArmedTimer(5000, pending);
fireTimer(5000);
const { result } = await pending;
sig.close();
const scan = scans().pop();
same([result.outcome, scan.crashedRuns], ['told', 1], 'two consecutive timeouts fail closed');
if (!scan.detail.includes('timed out after 5000 ms')) fail(`expected timeout detail, got: ${scan.detail}`);
same(sends().slice(before).some((s) => s.stdin.includes('a watchdog check does not work: `t3 workflow list` failed') && s.stdin.includes('timed out after 5000 ms')), true, 'Coordinator receives t3 workflow list failed alert');
same(timers.all.map((t) => t.ms), [5000, 5000, 5000, 5000, 5000], '4 initial queries plus 1 retry, each with 5000 ms timeout');
const recorded = fs.readFileSync(callsFile, 'utf8').trim().split('\n');
same(recorded.filter((l) => l === 'workflow list --limit 50 --json').length, 2, 'timed-out query retried at most once');
""" + WATCHDOG_END)


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
