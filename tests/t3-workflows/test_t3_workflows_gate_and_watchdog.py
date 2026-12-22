#!/usr/bin/env python3

"""Watchdog crash, triage and journal compatibility checks.
"""
from __future__ import annotations

import os
import unittest

import node_worker  # noqa: E402
from harness_lib import WATCHDOG, WATCHDOG_SETUP, WATCHDOG_END, run_harness, workflow_source  # noqa: E402


WATCHDOG_FAILURE_IDS = WATCHDOG_SETUP + r"""
reset();
const {summarizeCandidates} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const now = Date.now();
const scan = () => scanAndTell(now);
function distinctFailures(counter, ...ticks) {
  for (const tick of ticks) same([tick[counter],tick.details.length], [1,1], counter+' counted once');
  distinctIdentities(counter, ...ticks);
}
function distinctIdentities(counter, ...ticks) {
  const summary = summarizeCandidates(ticks[0]);
  const ids = new Set(), fingerprints = new Set();
  for (const tick of ticks) {
    same(tick.failureIds?.length, 1, counter+' one failure ID');
    same(summarizeCandidates(tick), summary, counter+' identical summary');
    same(tick.details, ticks[0].details, counter+' identical public evidence');
    ids.add(tick.failureIds[0]);
    fingerprints.add(watchdogMod.alertFingerprint(summary, tick.details, tick.failureIds));
  }
  same(ids.size, ticks.length, counter+' distinct failure IDs');
  same(fingerprints.size, ticks.length, counter+' distinct fingerprints');
  same(JSON.stringify([ticks,logRows(),sends()]).includes('private-'), false, counter+' keeps hidden evidence private');
}
"""


class T3WorkflowsTests(unittest.TestCase):
    # 35 s alone, one Node run of the whole watchdog scenario. CI's fast job sets FAST_LANE_SKIP_WATCHDOG=1 and skips it (dotfiles#1941); the full lane (scripts/ci-par.py, CRASH_ID) and a
    # direct run leave it unset and run it, and a PR that changes the watchdog's files runs it in its own ci.yml step.
    @unittest.skipIf(os.environ.get("FAST_LANE_SKIP_WATCHDOG") == "1", "runs in the full lane and on a PR that changes the watchdog's files, not in the fast job")
    def test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates(self):
        run_harness("watchdog", WATCHDOG)

    def test_clean_scan_and_replayed_standing_counts_never_send_or_ask(self):
        run_harness("watchdog-silence", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
for (const host of ['omarchy', 'agent-host', 'agent-host']) {
  process.env.STEWARD_HOSTNAME = host;
  const {result} = await runAsync(WD, {});
  same([result.outcome, result.candidateCount, result.triage], ['healthy', 0, 'skipped'], host);
}
const clean = script.journal['scan-recent-logs'];
script.replayJournal = {'scan-recent-logs': {...clean, candidateCount: 1, planRepeatFlagged: 1}};
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a replay with only standing flags');
same([asks.length, sends().length - before, calls(triageCalls).length], [0, 0, 0], 'no cards, Coordinator wakes or triage');
same(wdRows().filter(r => r.action === 'watchdog-delivery').length, 0, 'no attempted delivery');
""" + WATCHDOG_END)

    def test_fresh_ledger_thread_timeouts_are_logged(self):
        run_harness("watchdog-ledger-thread-timeout", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
fs.writeFileSync(verdictFile, JSON.stringify({...okVerdict,severity:'info',recommended_action:'ack'}));
process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger', `case "$2" in
  workstreams) echo '[{"name":"waiting","pane":"t3:slow"}]' ;;
  asks) echo '[]' ;;
  *) exit 1 ;; esac`);
process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'absent.sqlite'); // no database: the reader falls back to `thread show`
process.env.STEWARD_WATCHDOG_THREADS = '0';
process.env.WATCHDOG_T3_BIN = fakeBin('slow-thread', `[ "$1 $2 $6" = "thread show slow" ] || exit 1
exec tail -f /dev/null`);
const before = sends().length;
const {result} = await runAsync(WD, {});
const scan = script.journal['scan-recent-logs'];
same([scan.ledgerTimeouts,scans()[0].ledgerTimeouts], [1,1], 'timeout recorded in journal and scan log');
same([scan.sourceErrors,scan.details], [1,'source-error thread-read ledger:waiting (thread slow): thread show timed out'], 'scanner evidence');
const triage = script.journal['semantic-triage'];
same([triage.severity,triage.action], ['info','ack'], 'informational triage');
same(result.outcome, 'info-logged', 'ledger timeout alone');
told('ledger timeout alone', 'cannot read 1 owner thread, so a stall there is not seen: ledger:waiting (thread slow): thread show timed out');
same([asks.length,sends().length-before], [0,1], 'one message and no card');
""" + WATCHDOG_END)

    def test_alert_fingerprint_uses_only_the_scan_summary_and_unordered_details(self):
        run_harness("watchdog-fingerprint", r"""
const key = watchdogMod.alertFingerprint;
const original = key('2 source errors', ['a','b']);
same(key('2 source errors', ['b','a']), original, 'order does not identify a fault');
same(key('2 workflow failures', ['a','b']) === original, false, 'different signals');
same(key('2 source errors', ['a','c']) === original, false, 'different evidence');
same(key('2 source errors', ['a','b'], []), original, 'empty failure IDs preserve old fingerprints');
same(key('two failures', [], ['x','y']), key('two failures', [], ['y','x']), 'failure order is irrelevant');
same(key('one failure', ['a'], ['x']) === key('one failure', ['a'], ['y']), false, 'different failure ID');
same(key('one failure', ['a'], ['x']) === key('one failure', ['a'], []), false, 'missing failure ID');
console.log(JSON.stringify({ok:true}));
""")

    def test_failed_runs_with_the_same_id_prefix_have_distinct_stable_fingerprints(self):
        run_harness("watchdog-run-id-prefix", r"""
const {newStuckRuns} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const identify = id => {
  const found = {crashedRuns:0, details:[], stuck:[]};
  newStuckRuns([{id,name:'change',status:'failed',pauses:'1',detail:'same failure'}], {runs:{}}, found);
  return {details:found.details, id:found.failureIds[0], fingerprint:watchdogMod.alertFingerprint('one failed run', found.details, found.failureIds)};
};
const a = identify('aa11bb22-1111'), b = identify('aa11bb22-2222');
same(a.details, b.details, 'same public description');
same(a.id === b.id, false, 'full run IDs distinguish failures');
same(a.fingerprint === b.fingerprint, false, 'different cards');
same(identify('aa11bb22-1111'), a, 'same failure ID and fingerprint on repeat');
console.log(JSON.stringify({ok:true}));
""")

    def test_raise_faults_reports_only_new_or_rearmed_keys(self):
        run_harness("watchdog-raise-faults", r"""
const {raiseFaults} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const alerted = {}, a = 'chat|run-a', b = 'chat|run-b';
const observe = (...keys) => {
  const fresh = [];
  const details = raiseFaults(alerted, new Map(keys.map(key => [key,'stalled'])), key => fresh.push(key));
  return [details,fresh];
};
same(observe(a), [['stalled'],[a]], 'new key');
same(observe(a), [[],[]], 'unchanged key skips the callback');
same(observe(a,b), [['stalled'],[b]], 'different run with the same description');
same(observe(b), [[],[]], 'clearing a key raises nothing');
same(observe(a,b), [['stalled'],[a]], 'only the cleared key fires again');
console.log(JSON.stringify({ok:true}));
""")

    def test_stalled_thread_failure_ids_distinguish_runs_on_the_same_thread(self):
        run_harness("watchdog-stalled-run-ids", WATCHDOG_SETUP + r"""
reset();
makeT3Db(t3DbFile, {threads:[{id:'chat-stuck',ago:45.5}],
  runs:['private-run-a','private-run-b'].map(id => ({id,thread:'chat-stuck'}))});
const tick = await watchdogMod.scanCandidates(Date.now());
same([tick.stalledThreads,new Set(tick.failureIds).size], [2,2], 'one distinct ID per stalled run');
same(JSON.stringify([tick,logRows(),sends()]).includes('private-'), false, 'run IDs stay private');
""" + WATCHDOG_END)

    def test_liveness_failure_ids_distinguish_owner_evidence_and_destination(self):
        run_harness("watchdog-liveness-ids", WATCHDOG_FAILURE_IDS + r"""
process.env.WATCHDOG_T3_BIN = fakeBin('idle-thread', `echo '{"thread":{"settled":true}}'`);
const flagged = (owner, dest) => {
  process.env.AGENT_COORDINATOR_THREAD_ID = dest;
  process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger', `case "$2" in
    workstreams) echo '[{"name":"waiting","pane":"t3:${owner}"}]' ;;
    asks) echo '[]' ;;
  esac`);
  return scan();
};
distinctFailures('livenessFlagged', await flagged('private-a','coord-a'),
  await flagged('private-b','coord-a'), await flagged('private-b','coord-b'));
""" + WATCHDOG_END)

    def test_trace_failure_ids_distinguish_span_and_time_for_the_same_name(self):
        run_harness("watchdog-trace-ids", WATCHDOG_FAILURE_IDS + r"""
const crash = (spanId, at) => {
  fs.writeFileSync(tracePath, span(defectFailure, 1000, {spanId,endTimeUnixNano:String(BigInt(at)*1000000n)}));
  return scan();
};
distinctFailures('traceErrors', await crash('private-a',now-1000),
  await crash('private-b',now-1000), await crash('private-b',now-500));
""" + WATCHDOG_END)

    def test_unconfirmed_deliveries_have_distinct_ids_without_exposing_the_body(self):
        run_harness("watchdog-readback-ids", WATCHDOG_FAILURE_IDS + r"""
fs.mkdirSync(opsDir, {recursive:true});
const failed = async (kind, dest, marker) => {
  const delivery = {kind,dest,marker,sentAt:now-HOUR,attempt:2,anchor:'unknown',outcome:'pending',body:'private-'+marker};
  fs.writeFileSync(path.join(opsDir,'watchdog-alerted.json'), JSON.stringify({deliveries:[delivery]}));
  const tick = await scan();
  same([tick.readbackFailures,tick.cardReadbackFailures,tick.details], [1,0,[]], 'one non-card receipt missing');
  return tick;
};
distinctIdentities('readbackFailures',
  await failed('quiet','coord-a','first'),
  await failed('open-items','coord-a','first'),
  await failed('quiet','coord-b','first'),
  await failed('quiet','coord-a','second'));
""" + WATCHDOG_END)

    def test_scan_command_failures_distinguish_private_stderr_after_the_first_line(self):
        run_harness("watchdog-scan-command-ids", WATCHDOG_FAILURE_IDS + r"""
delete process.env.WATCHDOG_T3_LIST_FILE;
process.env.WATCHDOG_T3_BIN = fakeBin('broken-list', 'echo "$TEST_REASON" >&2; exit 1');
const failed = reason => {
  process.env.TEST_REASON = reason;
  return scan();
};
distinctFailures('crashedRuns', await failed('private-a'), await failed('private-b'));
""" + WATCHDOG_END)

    def test_distinct_owners_keep_their_order_after_prefix_removal(self):
        owners = run_harness("ledger-owners", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const rows = [
  {pane:'one', conversation:'one'}, {pane:'t3:one', conversation:'one'},
  {pane:'t3:one', conversation:'t3:one'}, {pane:'two', conversation:'t3:one'},
];
console.log(JSON.stringify(holdSnapshot(rows, '', 0, {}).items.map(item => item.owner)));
""")
        self.assertEqual(owners, [["one"], ["one"], ["one"], ["two", "one"]])

    def test_a_lasting_read_error_is_told_once_until_a_good_read(self):
        run_harness("watchdog-source-errors", r"""
runScenario(async () => {
  const {watchdogPaths} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  const paths = watchdogPaths('', '');
  fs.mkdirSync(path.dirname(paths.alertedPath), {recursive:true});
  const scan = async (fresh, ongoing, why, source) => {
    const found = await scanAndTell(Date.now());
    const told = found.details.filter(d => d.startsWith('source-error ')).length;
    same([found.sourceErrors, told, found.ongoingSourceErrors], [fresh, fresh, ongoing], why);
    const lines = found.stuck.map(line => /^the watchdog cannot read (?:a source|\d+ owner threads?), so .*?: (\S+?):? /.exec(line)?.[1]).filter(Boolean);
    same(lines, fresh ? [source] : [], why+': what the Coordinator is told');
  };
  const ledger = body => { process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger-'+Math.random(), body); };
  const owner = `case "$2" in
    workstreams) echo '[{"name":"work","pane":"t3:one","conversation":"one"}]' ;;
    asks) echo '[]' ;;
  esac`;
  process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'broken.sqlite');
  fs.writeFileSync(process.env.WATCHDOG_T3_DB, 'not a database');
  ledger(owner);
  await scan(1, 1, 'one thread under two names is one error', 'ledger:work');
  await scan(0, 1, 'the same error again');
  ledger('exit 1');
  await scan(1, 2, 'a failed ledger is new, and hides the thread without clearing it', 'ledger');
  ledger(owner);
  await scan(0, 1, 'the ledger is back, the thread is still unreadable');
  ledger('[ "$2" = workstreams ] || exit 1; echo "[]"');
  await scan(1, 2, 'failed asks clear nothing', 'ledger-asks');
  fs.writeFileSync(paths.openItemsPath, '{');
  ledger('echo "[]"');
  await scan(1, 2, 'failed gates clear only what was read', 'open-gates');
  process.env.STEWARD_WATCHDOG_LIVENESS = '0';
  await scan(0, 2, 'a check that is off clears nothing');
  delete process.env.STEWARD_WATCHDOG_LIVENESS;
  fs.writeFileSync(paths.openItemsPath, '{"items":{}}');
  await scan(0, 0, 'a good read clears them');
  ledger(owner);
  await scan(1, 1, 'and the next failure is told again', 'ledger:work');
  console.log(JSON.stringify({ok:true}));
});
""")

    def test_sqlite_live_states_and_cli_only_when_unavailable(self):
        result = run_harness("ledger-live", r"""
runScenario(async () => {
  const {threadLiveState} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  const db = path.join(tmpRoot, 'ledger #1?.sqlite');
  const openRuns = ['running','queued','starting','preparing','waiting'];
  const activeItems = ['command_execution','dynamic_tool'].flatMap(type =>
    ['pending','running','waiting'].map(status => ({thread:type+'-'+status, type, status})));
  const live = [...openRuns, ...activeItems.map(i => i.thread), 'child','child-less','link','ask','watching'];
  const idle = ['done','finished-running','empty','settled-link','unrelated','watch-ended','left-over'];
  const more = {watching:{payload:{pullRequests:[{number:1},{number:2, watch:{passed:false}}]}},
    'watch-ended':{payload:{pullRequests:[{number:1, watch:null, endedWatch:{passed:true}}]}}};
  makeT3Db(db, {
    threads: [...live.concat(idle).map(id => ({id, ...more[id]})), {id:'gone', deleted:true}],
    runs: [
      ...openRuns.map(status => ({id:status, thread:status, status})),
      {id:'finished', thread:'finished-running', status:'running', done:true},
      {id:'done', thread:'done', status:'completed', done:true},
      {id:'gone', thread:'gone', status:'running'},
      {id:'helper-busy', thread:'helper-busy', status:'running'},
      {id:'helper-done', thread:'helper-done', status:'completed', done:true},
    ],
    requests: [{thread:'ask', status:'pending'}, {thread:'done', status:'answered'}],
    subagents: [
      {id:'active', thread:'child', child:'helper-busy', status:'running'},
      {id:'native', thread:'child-less', child:null, status:'running'},
      {id:'left-over', thread:'left-over', child:'helper-done', status:'running'},   // its helper finished, but T3 still says "running"
      {id:'inactive', thread:'done', status:'idle'},
    ],
    items: [
      ...activeItems,
      {thread:'link', type:'link_request', status:'waiting'},
      {thread:'settled-link', type:'link_request', status:'completed'},
      {thread:'unrelated', type:'message', status:'waiting'},
      {thread:'left-over', type:'subagent', status:'running'},
      ...['command_execution','dynamic_tool','subagent'].map(type => ({thread:'done', type, status:'completed'})),
    ],
  });
  const t3Bin = fakeBin('ledger-thread', `[ "$*" = "thread show --messages 1 --json absent" ] || exit 9
echo '{"thread":{"activeRunId":"active"}}'`);
  const paths = {t3Db: db, sqliteBin:'sqlite3', t3Bin};
  for (const id of live) same(await threadLiveState(paths, id), 'live', id);
  for (const id of idle) same(await threadLiveState(paths, id), 'idle', id);
  for (const id of ['gone','absent']) same(await threadLiveState(paths, id), 'missing', id);
  const made = {...paths, t3Db: t3MadeDb()};
  for (const [id, state] of [['made-running','live'], ['made-background','live'], ['made-second-session','live'], ['made-background-done','idle'], ['made-done','idle'], ['absent','missing']]) same(await threadLiveState(made, id), state, `${id} in T3's own database`);
  same(await threadLiveState({...paths, t3Db: db+'.absent'}, 'absent'), 'live', 'no database');
  same(await threadLiveState({...paths, sqliteBin:'/nonexistent/sqlite3'}, 'absent'), 'live', 'no sqlite');
  const broken = path.join(tmpRoot, 'broken.sqlite');
  fs.writeFileSync(broken, 'unreadable');
  await require('node:assert/strict').rejects(threadLiveState({...paths, t3Db:broken}, 'absent'), /sqlite3/);
  console.log(JSON.stringify({ok:true}));
});
""")
        self.assertTrue(result["ok"])

    def test_failed_thread_reads_distinguish_owners_of_the_same_ledger_item(self):
        run_harness("watchdog-thread-read-ids", WATCHDOG_FAILURE_IDS + r"""
process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'absent.sqlite'); // no database: the reader falls back to `thread show`
process.env.STEWARD_WATCHDOG_THREADS = '0'; // the stall check would count the absent database as its own failure
process.env.WATCHDOG_T3_BIN = fakeBin('unreadable-thread', 'exit 2');
const failed = owner => {
  process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger', `case "$2" in
    workstreams) echo '[{"name":"waiting","pane":"t3:${owner}"}]' ;;
    asks) echo '[]' ;;
  esac`);
  return scan();
};
const ticks = [await failed('owner-a'), await failed('owner-b')];
same(ticks.map(tick => tick.details.map(line => /\(thread (\S+)\)/.exec(line)?.[1])), [['owner-a'],['owner-b']], 'the line names the thread');
same(new Set(ticks.map(tick => watchdogMod.alertFingerprint(summarizeCandidates(tick), tick.details, tick.failureIds))).size, 2, 'two threads are two faults');
""" + WATCHDOG_END)

    def test_agent_check_spikes_distinguish_errors_beyond_the_first_example(self):
        run_harness("watchdog-agent-check-ids", WATCHDOG_FAILURE_IDS + r"""
const row = {utc:iso(1000),action:'stop',outcome:'error'};
const spike = async rule => {
  writeJsonl(acLog, [...Array(4).fill(row), {...row,rule}]);
  const tick = await scan();
  same(tick.agentCheckErrors, 5, 'new episode');
  return tick;
};
const first = await spike('private-a');
writeJsonl(acLog, []);
await scan();
distinctIdentities('agentCheckErrors', first, await spike('private-b'));
""" + WATCHDOG_END)

    def test_only_a_main_fault_opens_a_card_and_only_a_stuck_line_wakes_the_coordinator(self):
        run_harness("watchdog-routing", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const clean = script.journal['scan-recent-logs'];
same(clean.stuck, [], 'a clean scan journals an empty stuck list');
const tick = async (fields, severity='critical', action='investigate') => {
  const sent = sends().length, opened = asks.length, rows = wdRows().length;
  script.replayJournal = {'scan-recent-logs': {...clean, candidateCount:1, ...fields}};
  fs.writeFileSync(verdictFile, JSON.stringify({...okVerdict, severity, recommended_action:action}));
  const {result} = await runAsync(WD, {});
  return {outcome:result.outcome, cards:asks.length-opened, sent:sends().slice(sent), row:wdRows().slice(rows).at(-1)};
};
// Vague signals: a row with the verdict on it, however bad triage thinks it is.
const vague = {workflowFailures:1, crashedRuns:1, traceErrors:1, errorsLastHour:9, sourceErrors:1, readbackFailures:1, livenessFlagged:1};
for (const [field, count] of Object.entries(vague)) for (const severity of ['info','warn','critical']) {
  const t = await tick({[field]:count, details:field+' fault'}, severity);
  same([t.outcome,t.cards,t.sent.length], ['info-logged',0,0], field+' '+severity);
  same([t.row.outcome,t.row.triageSeverity,t.row.triageAction], ['info-logged',severity,'investigate'], field+' row');
}
// A failed triage changes nothing: the row says so, and no card opens.
fs.writeFileSync(verdictFile, 'no verdict');
script.replayJournal = {'scan-recent-logs': {...clean, candidateCount:1, sourceErrors:1, details:'source-error ledger: failed'}};
const [untriagedCards, untriagedSends] = [asks.length, sends().length];
same((await runAsync(WD, {})).result, {outcome:'info-logged', errorsLastHour:0, candidateCount:1, triage:'failed'}, 'failed triage');
same([asks.length-untriagedCards, sends().length-untriagedSends, wdRows().at(-1).triageOk], [0,0,false], 'failed triage is a row');
// A main fault: one card, one notice. This is the alert for a merge with no record.
const main = await tick({mainAlerts:1, details:'dotfiles: merge abc123 has no review record'});
same([main.outcome,main.cards,main.sent.map(s => s.args[2])], ['alerted:ack',1,['coord-thread']], 'main fault');
// A run from before the stuck lines keeps its older rule: an "info, acknowledge" verdict on soft signals, or on ledger timeouts alone, opened no card. Anything else did.
const old = async (fields, ...verdict) => { const t = await tick({stuck:undefined, ...fields}, ...verdict); return [t.outcome, t.cards]; };
const timeouts = {candidateCount:2, sourceErrors:2, ledgerTimeouts:2};
for (const [what, fields, verdict, want] of [
  ['soft, acknowledged', {workflowFailures:1}, ['info','ack'], ['info-logged',0]],
  ['ledger timeouts, acknowledged', timeouts, ['info','ack'], ['info-logged',0]],
  ['soft, worse', {workflowFailures:1}, ['warn','ack'], ['alerted:ack',1]],
  ['soft, to look into', {workflowFailures:1}, ['info','investigate'], ['alerted:ack',1]],
  ['another source error', {...timeouts, ledgerTimeouts:1}, ['info','ack'], ['alerted:ack',1]],
  ['ledger timeouts and a failure', {...timeouts, candidateCount:3, workflowFailures:1}, ['info','ack'], ['alerted:ack',1]],
]) same(await old({details:what, ...fields}, ...verdict), want, 'an old run: '+what);
// Stuck work: one message with every line, no card, and it says nothing was changed.
const lines = ['stalled thread one', 'missed wake: steward-x'];
const stuck = await tick({stalledThreads:1, missedWakes:1, candidateCount:2, details:lines.join('\n'), stuck:lines});
same([stuck.outcome,stuck.cards,stuck.sent.length,stuck.sent[0].args[2],stuck.row.stuck], ['info-logged',0,1,'coord-thread',2], 'stuck work');
for (const text of [...lines, 'Nothing was changed']) if (!stuck.sent[0].stdin.includes(text)) fail('stuck message lacks '+text);
// Both at once: the card and the message each go out once.
const both = await tick({mainAlerts:1, stalledThreads:1, candidateCount:2, details:'dotfiles: RED\nstalled thread one', stuck:['stalled thread one']});
same([both.outcome,both.cards,both.sent.length], ['alerted:ack',1,2], 'main fault with stuck work');
// A stuck message that could not be sent opens the card, so the work is not lost.
setSendMode('fail');
const unsent = await tick({stalledThreads:1, details:'stalled thread one', stuck:['stalled thread one']});
same([unsent.outcome,unsent.cards], ['alerted:ack',1], 'unsent stuck work');
setSendMode('ok');
""" + WATCHDOG_END)

    def test_a_review_going_in_circles_is_flagged_once(self):
        run_harness("watchdog-circles", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const row = {ts:new Date().toISOString(), action:'review', stage:'circles', outcome:'churn', run:'r1', repo:'o/r', pr:7, round:3, reason:'the findings repeat'};
writeJsonl(path.join(tmpState, 'coordinator/actions.jsonl'), [row, {...row, run:'r2', outcome:'progress'}, {...row, run:'r3', stage:'result'}, {...row, run:'r4', ts:new Date(Date.now()-86400000).toISOString()}]);
const {result} = await runAsync(WD, {});
const line = 'going in circles: o/r#7, review round 3: the findings repeat';
same(script.journal['scan-recent-logs'].stuck, [line], 'one line for the one fresh row');
same([result.outcome, asks.length, scans().pop().churnAlerts], ['info-logged', 0, 1], 'no card');
same(sends().filter(s => s.stdin.includes(line)).map(s => s.args[2]), ['coord-thread'], 'one message');
await runAsync(WD, {});
same([sends().filter(s => s.stdin.includes(line)).length, scans().pop().churnAlerts], [1, 0], 'not flagged again');
""" + WATCHDOG_END)

    def test_a_card_opened_before_the_routing_change_still_takes_its_answer(self):
        run_harness("watchdog-old-card", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
// What the workflow before this change (main at 7bfc41f48) recorded for one failed turn, up to its open card. Recorded by running that code on this same bench.
const zero = Object.fromEntries(['errorsLastHour','crashedRuns','notifyFailures','traceErrors','planeSyncFailures','planeSyncStale','linksExpiring','missedWakes','incompleteApprovals','stalledThreads','threadCheckFailures','orphanSubagents',
  'stewardFaults','mainAlerts','sourceErrors','ledgerTimeouts','livenessSources','livenessItems','livenessFlagged','readbackFailures','cardReadbackFailures','cardNoticeFailures','noticeCut'].map(k => [k, 0]));
script.replayJournal = {
  'scan-recent-logs': {...zero, enabled:true, workflowFailures:1, candidateCount:1, sourceStatus:'ledger=missing', details:'change end turn-failed',
    failureIds:['6637cc58ab32e8f79b0c73de5d2a3ef1a51a1e0524a7c296b6a5fe1dcba4ecd4'], quietItems:[], gates:{ran:true, ok:false, trackedAt:'2026-12-22T15:45:10.770Z', waitingThreads:[]}},
  'process-open-items': {ok:true, detail:'', tracked:0, sent:0, carded:0, cleared:0},
  'semantic-triage': {ok:true, severity:'warn', summary:'1 workflow failure in the latest watchdog scan', action:'investigate', detail:''},
  'resolve-thread': {ok:true, threadId:'coord-thread', source:'env'},
  'notify-coordinator-card': {ok:true},
  'notify-watchdog-alert': {notified:false, startedAtMs:1797954310914, reason:'', mover:'owner'},
};
const sent = sends().length;
script.suspendAt = name => name === 'watchdog-alert';
const waiting = await runUntilSuspended(WD, {});
same(waiting.suspended, true, 'the old card is open');
const card = script.openCards[0];
same([card.opts.title, card.opts.data.fingerprint], ['Watchdog [warn, suggests investigate]: 1 workflow failure in the latest watchdog scan', '604299d8a737886cd666c3127da6850e734c59cf84cfec956304d4eb3f882dad'], 'the same card as before the change');
same(card.opts.choices.map(c => c.value), ['ack','investigate','disable-all'], 'the answers a waiting card was opened with');
script.suspendAt = null;
const {result} = await runAsync(WD, {}, waiting.runId);
same(result.outcome, 'alerted:ack', 'the answer still ends the run');
same(sends().length-sent, 0, 'nothing is sent again');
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
same([firstScan.failureIds.length,scan.failureIds.length], [1,1], 'one ID per counted failure');
same(firstScan.failureIds[0] === scan.failureIds[0], false, 'different details have different IDs');
const output = [firstScan,scan,logRows().filter(r => r.workflow === WD),sends().slice(before)];
same(JSON.stringify(output).includes('private-'), false, 'watchdog output excludes private details');

const later = Date.now() + 3*HOUR;
fs.appendFileSync(wfLog, JSON.stringify({...failure,utc:new Date(later).toISOString(),detail:'private-second'})+'\n');
same((await watchdogMod.scanCandidates(later)).failureIds, scan.failureIds, 'same ID after the failure re-arms');
""" + WATCHDOG_END)

    def test_changed_failed_run_is_logged_again_without_exposing_detail(self):
        run_harness("watchdog-changed-run", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
const tick = async detail => {
  fs.writeFileSync(t3ListFile, JSON.stringify([{runId:'aa11bb22cc33',workflow:'change',status:'failed',pauses:1,detail}]));
  same((await runAsync(WD, {})).result.outcome, 'info-logged', 'new run state is logged');
  return script.journal['scan-recent-logs'];
};
const a = await tick('private-first'), b = await tick('private-second');
same([a.details,b.details], Array(2).fill('run change aa11bb22 is failed'), 'identical public evidence');
same(a.failureIds[0] === b.failureIds[0], false, 'distinct states');
same([a.stuck,b.stuck], Array(2).fill(['run change aa11bb22 is failed']), 'each state is told');
same([asks.length,sends().length-before], [0,2], 'one message per state and no card');
same(JSON.stringify([a,b,logRows(),sends().slice(before)]).includes('private-'), false, 'private details stay local');
""" + WATCHDOG_END)

    def test_waiting_alert_suppresses_only_matching_wake_and_card_until_expiry(self):
        run_harness("waiting-watchdog-alert", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const scan = {...script.journal['scan-recent-logs'], candidateCount:1, mainAlerts:1, failureIds:['one'], details:'dotfiles: RED tests failed'};
script.replayJournal = {'scan-recent-logs':scan};
const before = sends().length;
script.suspendAt = name => name === 'watchdog-alert';
const first = await runUntilSuspended(WD, {});
same(first.suspended, true, 'waiting');
const journal = {...script.replayJournal, ...script.journal};
const card = script.openCards[0];
same(card.opts.timeout, '4 hours', 'bounded wait');
script.suspendAt = null;
fs.writeFileSync(openQuestionsFile, JSON.stringify([{runId:first.runId, name:card.name, request:card.opts}]));
const verdict = journal['semantic-triage'];
for (const change of [{}, {summary:'Reworded'}, {severity:'critical'}, {action:'ack'},
                      {ok:false,detail:'triage timed out'}, {ok:false,detail:'triage returned an unusable verdict'}]) {
  script.replayJournal = {'scan-recent-logs':scan, 'semantic-triage':{...verdict,...change}};
  same((await runAsync(WD, {})).result.outcome, 'deduped', 'same evidence despite '+JSON.stringify(change));
  const row = wdRows().at(-1);
  same([row.outcome,row.matchedRunId,row.fingerprint], ['deduped',first.runId,card.opts.data.fingerprint], 'matching card logged');
}
same([asks.length, sends().length-before], [0,1], 'no repeated card or wake');
script.replayJournal = {'scan-recent-logs':{...scan,details:'dotfiles: merge abc123 has no review record'}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'different failure with identical counts');
script.replayJournal = {'scan-recent-logs':{...scan,workflowFailures:1,candidateCount:2}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'different counts with identical details');
script.replayJournal = {'scan-recent-logs':{...scan,failureIds:['two']}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'the same words about a different failure');
same([asks.length, sends().length-before], [3,4], 'each distinct fault opens a card and sends a notice');
fs.writeFileSync(openQuestionsFile, '[]');
script.replayJournal = journal;
script.timeoutAsks.add(card.name);
same((await runAsync(WD, {}, first.runId)).result.outcome, 'alert-timeout', 'expiry');
same(wdRows().at(-1).outcome, 'alert-timeout', 'expiry logged');
same(sends().length-before, 4, 'resuming does not resend');
script.timeoutAsks.clear();
fs.writeFileSync(verdictFile, JSON.stringify(okVerdict));
script.replayJournal = {'scan-recent-logs':scan};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'expired alert no longer blocks');
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'answered alert no longer blocks');
fs.writeFileSync(openQuestionsFile, 'unavailable');
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'an unreadable list cannot silence an alert');
const unavailable = () => wdRows().filter(r => r.outcome==='dedup-unavailable').at(-1).detail;
same(/SyntaxError|JSON/.test(unavailable()), true, 'malformed question list diagnosed');
fs.rmSync(openQuestionsFile);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'missing list cannot silence an alert');
same(/ENOENT/.test(unavailable()), true, 'file error distinguished from malformed JSON');
""" + WATCHDOG_END)

    def test_open_alerts_validate_the_entire_list_before_accepting_a_match(self):
        run_harness("watchdog-open-alerts", r"""
const assert = require('node:assert/strict');
const match = questions => watchdogMod.matchOpenAlerts(questions, 'key');
const name = 'watchdog-alert', runId = 'first', request = {data:{fingerprint:'key'}};
const matching = {name,runId,request};
const untagged = [{name,runId:'old',request:{}}, {name,runId:'empty-data',request:{data:{}}}];
same(match([{name:'other'},...untagged,matching]), {matchedRunId:runId,untaggedRunIds:['old','empty-data']}, 'valid list');
same(match([{name,runId,request:{data:{fingerprint:'other'}}}]).matchedRunId, undefined, 'different evidence');
assert.throws(() => match({}));
for (const bad of [42,null,[],{},{name:null},{name:1}]) {
  assert.throws(() => match([bad,matching]));
}
assert.throws(() => match([matching,42]));
for (const id of [undefined,null,'','  ',42]) {
  assert.throws(() => match([{name,runId:id,request},matching]));
}
for (const value of [undefined,null,[],42,'text']) {
  assert.throws(() => match([{name,runId,request:value},matching]));
}
for (const data of [null,[],42,'text']) {
  assert.throws(() => match([{name,runId,request:{data}},matching]));
}
for (const fingerprint of [null,[],{},42,false,'','   ']) {
  const bad = {name,runId:'bad',request:{data:{fingerprint}}};
  assert.throws(() => match([bad]));
  assert.throws(() => match([bad,matching]));
  assert.throws(() => match([matching,bad]));
}
console.log(JSON.stringify({ok:true}));
""")

    def test_unreadable_alert_lookup_never_suppresses_a_card_or_coordinator_notice(self):
        run_harness("watchdog-unreadable-alert", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const scan = {...script.journal['scan-recent-logs'], candidateCount:1, mainAlerts:1, failureIds:['one'], details:'dotfiles: RED tests failed'};
script.replayJournal = {'scan-recent-logs':scan};
await runAsync(WD, {});
const {name,opts} = asks[0];
const untagged = {name,runId:'old',request:{title:opts.title}};
delete process.env.WATCHDOG_T3_QUESTIONS_FILE;
process.env.WATCHDOG_T3_BIN = fakeBin('lookup', `[ "$*" = "workflow questions --json" ] || exit 1
cat '${openQuestionsFile}'`);
const check = async (label, questions, category) => {
  fs.writeFileSync(openQuestionsFile, JSON.stringify(questions));
  const rows = wdRows().length, sent = sends().length, opened = asks.length;
  same((await runAsync(WD, {})).result.outcome, 'alerted:ack', label);
  const diagnostics = wdRows().slice(rows).filter(r => r.outcome.startsWith('dedup'));
  same(diagnostics.map(r => r.outcome), ['dedup-unavailable'], label+' logged');
  same(diagnostics[0].detail.includes(category), true, label+' identifies '+category);
  same(asks.slice(opened).map(a => a.name), ['watchdog-alert'], label+' card');
  same(sends().slice(sent).map(s => s.args[2]), ['coord-thread'], label+' Coordinator notice');
};
const matching = {name,runId:'matching',request:opts};
fs.writeFileSync(openQuestionsFile, JSON.stringify([untagged,matching]));
const skipIds = () => wdRows().filter(r => r.outcome==='dedup-skip-untagged').map(r => r.untaggedRunId);
same((await runAsync(WD, {})).result.outcome, 'deduped', 'valid match through the CLI');
same(wdRows().at(-1).matchedRunId, 'matching', 'matching run logged');
same(skipIds(), ['old'], 'untagged card logged alongside a match');
fs.writeFileSync(openQuestionsFile, JSON.stringify([untagged]));
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'same title without a fingerprint cannot suppress an alert');
same(skipIds(), ['old','old'], 'untagged card logged when no match exists');
await check('invalid list', {}, 'array');
await check('malformed question before a match', [42,matching], 'name');
await check('missing run ID', [{name,request:opts},matching], 'runId');
await check('invalid request', [{name,runId:'bad',request:'PRIVATE_REQUEST_TEXT'},matching], 'request');
await check('invalid data', [{name,runId:'bad',request:{data:null}},matching], 'data');
await check('blank fingerprint after a match', [untagged,matching,{name,runId:'bad',request:{data:{fingerprint:'   '}}}], 'fingerprint');
same(fs.readFileSync(wfLog,'utf8').includes('PRIVATE_REQUEST_TEXT'), false, 'validation logs exclude request contents');
process.env.WATCHDOG_T3_BIN = fakeBin('failed-lookup', `[ "$*" = "workflow questions --json" ] || exit 1
echo SECRET_STDERR_TOKEN >&2
exit 23`);
await check('failed lookup command', [matching], '23');
same(fs.readFileSync(wfLog,'utf8').includes('SECRET_STDERR_TOKEN'), false, 'private stderr stays out of the workflow log');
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
const clean = script.journal['scan-recent-logs'];
for (const fields of [{churnAlerts:1}, {planRepeatNew:1}, {waiverNew:1}, {mainAlerts:1, details:'  '}, {errorsLastHour:4}]) {
  script.replayJournal = {'scan-recent-logs': {...clean, candidateCount:1, ...fields}};
  same((await runAsync(WD, {})).result.outcome, 'healthy', 'retired or empty replay');
}
same([asks.length, sends().length-before, calls(triageCalls).length], [0,0,0], 'no card, wake or triage');
""" + WATCHDOG_END)

    def test_old_deliveries_cannot_wake_a_quiet_coordinator(self):
        run_harness("stale-notices", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
const before = sends().length;
process.env.WATCHDOG_LEDGER_BIN = fakeBin('empty-ledger', 'echo "[]"');
const deliveries = ['watchdog-alert', 'plan-repeat', 'liveness', 'quiet'].map(kind => ({
  kind, marker:kind, dest:'coord-thread', attempt:1, anchor:'unknown', outcome:'pending',
  sentAt:Date.now() - (kind === 'quiet' ? 25 : 1)*HOUR, body:'stale', items:['ledger:closed']
}));
fs.mkdirSync(opsDir, {recursive:true});
fs.writeFileSync(path.join(opsDir,'watchdog-alerted.json'), JSON.stringify({deliveries}));
const {result} = await runAsync(WD, {});
same([result.outcome, result.candidateCount], ['receipt-unconfirmed',0], 'only the card diagnostic remains');
const {details,failureIds} = script.journal['scan-recent-logs'];
const fingerprint = watchdogMod.alertFingerprint;
same(fingerprint('', details ? details.split('\n') : [], failureIds), fingerprint('', []), 'a card receipt cannot change the alert fingerprint');
same([asks.length, sends().length-before, calls(triageCalls).length], [0,0,0], 'no stale retry or follow-up card');
""" + WATCHDOG_END)

    def test_liveness_delivery_requires_a_confirmed_resolution(self):
        run_harness("liveness-receipts", WATCHDOG_SETUP + r"""
reset();
const file = path.join(opsDir, 'watchdog-alerted.json');
const now = Date.now();
const deliveries = ['liveness', 'main-escalation'].map(kind => ({
  kind, marker:kind, dest:'coord-thread', attempt:1, anchor:'unknown', outcome:'pending',
  sentAt:now-60000, body:'still waiting', items:['ledger:closed','ledger:waiting']
}));
fs.mkdirSync(opsDir, {recursive:true});
fs.writeFileSync(file, JSON.stringify({deliveries}));
const statuses = () => JSON.parse(fs.readFileSync(file, 'utf8')).deliveries.map(d => d.outcome);
const pending = ['pending','pending'];
process.env.WATCHDOG_LEDGER_BIN = fakeBin('failed-ledger', 'exit 1');
same((await watchdogMod.scanCandidates(now)).sourceStatus, 'ledger=error', 'failed ledger read');
same(statuses(), pending, 'read failure cannot resolve a delivery');
process.env.WATCHDOG_LEDGER_BIN = fakeBin('empty-ledger', 'echo "[]"');
process.env.STEWARD_WATCHDOG_LIVENESS = '0';
await watchdogMod.scanCandidates(now);
same(statuses(), pending, 'disabled liveness cannot resolve a delivery');
delete process.env.STEWARD_WATCHDOG_LIVENESS;
process.env.WATCHDOG_LEDGER_BIN = fakeBin('unknown-thread', `case "$2" in
 workstreams) echo '[{"name":"waiting","pane":"t3:unknown"}]' ;;
 asks) echo '[]' ;;
esac`);
process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'absent.sqlite'); // no database: the reader falls back to `thread show`
process.env.WATCHDOG_T3_BIN = fakeBin('unreadable-thread', 'exit 2');
const unknown = await watchdogMod.scanCandidates(now);
same(unknown.ledgerTimeouts, 0, 'a failed thread command did not time out');
if (!unknown.details.some(d => d.includes('thread-read ledger:waiting'))) fail('missing unreadable thread evidence');
same(statuses(), pending, 'one unknown item keeps both notices pending');
process.env.WATCHDOG_LEDGER_BIN = fakeBin('empty-ledger', 'echo "[]"');
await watchdogMod.scanCandidates(now);
same(statuses(), ['superseded','superseded'], 'a clean empty ledger settles both');
""" + WATCHDOG_END)

    def test_owner_command_pins_only_the_current_park_across_cold_starts(self):
        run_harness("owner-command", WATCHDOG_SETUP + r"""
reset();
const parked_at = iso(45*24*HOUR);
const park = {name:'example', status:'parked', pane:'t3:lead', parked_at, updated_by:'coordinator', parked_why:'paused'};
process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger', `case "$2" in
 workstreams) echo '${JSON.stringify([park])}' ;;
 asks) echo '[]' ;;
esac`);
const before = sends().length;
execFileSync('python3', [path.resolve(wfDir, '../../dot_local/bin/executable_gate-park'), '--owner', park.name, '--parked-at', parked_at]);
for (let i=0; i<2; i++) {
  fs.rmSync(path.join(opsDir,'watchdog-alerted.json'), {force:true});
  same((await runAsync(WD, {})).result.candidateCount, 0, 'no expiry after 45 days');
  same(scans().pop().livenessItems, 1, 'the ledger was read');
}
same([asks.length, sends().length-before], [0,0], 'no stale owner notifications');
""" + WATCHDOG_END)

    def test_owner_command_survives_a_ledger_rename(self):
        run_harness("renamed-owner-park", WATCHDOG_SETUP + r"""
reset();
const parked_at = iso(90*24*HOUR);
const park = {id:17, name:'renamed', status:'parked', pane:'t3:lead', parked_at, parked_why:'waiting'};
execFileSync('python3', [path.resolve(wfDir, '../../dot_local/bin/executable_gate-park'), '--owner', 'original',
  '--id', String(park.id), '--parked-at', parked_at]);
process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger', `case "$2" in
 workstreams) echo '${JSON.stringify([park])}' ;;
 asks) echo '[]' ;;
esac`);
const found = await watchdogMod.scanCandidates(Date.now());
same([found.livenessItems, found.livenessFlagged, found.sourceErrors], [1,0,0], 'the numeric ledger id survives a rename');
const log = logRows().find(row => row.outcome === 'owner-hold-recorded');
if (log.id === String(park.id) || log.workstream_id !== String(park.id)) fail('workstream id must not overwrite the log event id');
""" + WATCHDOG_END)

    def test_authoritative_state_holds_and_legacy_spellings(self):
        run_harness("state-owner-park", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-01-01T00:00:00Z'), now = at + 90*86400000;
const prior = {'state:mcp:lead':String(at)};
const held = (note, rows=[]) => [...holdSnapshot([], note, now, prior, rows).threads];
for (const heading of ['Owner held', 'Owner-held', 'Owner   held', 'Owner - held']) {
  same(held('- **'+heading+':** `t3:mcp:lead`'), ['mcp:lead'], heading);
}
const record = {name:'mcp:lead', owner_hold:true, parked_at:new Date(at).toISOString()};
same(held('- **Parked:** `mcp:lead`', [record]), ['mcp:lead'], 'named hold survives the agent cap');
same(held('## Held — pending review\n- `mcp:lead`', [{...record, name:'other', thread:'t3:mcp:lead'}]), ['mcp:lead'], 'explicit thread in a held section');
same(held('- **Parked:** `mcp:lead`'), [], 'unmarked state park expires');
same(held('', [record]), [], 'removing the state entry releases it');
const park = {name:'  work  ', id:17, pane:'t3:x', parked_at:record.parked_at, status:'parked', parked_why:'waiting'};
same([...holdSnapshot([park], '', now, {}, [{...record,name:'work'}]).threads], ['x'], 'trim legacy names');
same([...holdSnapshot([park], '', now, {}, [{...record,id:'17',parked_at:new Date(at-1).toISOString()}]).threads], [], 'id still needs the exact event');
console.log(JSON.stringify({ok:true}));
""")

    def test_state_owner_hold_ends_even_if_the_thread_is_still_mentioned(self):
        run_harness("state-owner-release", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-01-01T00:00:00Z');
const record = {name:'mcp:lead', owner_hold:true, parked_at:new Date(at).toISOString()};
const prior = {'state:mcp:lead':String(at)};
for (const note of ['- **In flight:** `mcp:lead`', '- **Waiting:** `mcp:lead`', '- `mcp:lead` resumed', '## Parked\n## In flight\n- `mcp:lead`']) {
  const released = holdSnapshot([], note, at+90*86400000, prior, [record]);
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
const scan = (text, hours, prior={}) => holdSnapshot([], text, at+hours*hour, prior, [record]);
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
  same([...holdSnapshot([], note, at+72*hour, again.anchors, [mark]).threads], expected, 'only marks after release count');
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
const scan = (text, hours, prior, marks=[record]) => holdSnapshot([], text, at+hours*hour, prior, marks);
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

    def test_hold_expiry_authorship_and_cleanup(self):
        run_harness("hold-expiry", r"""
const { holdSnapshot } = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-12-19T00:00:00.123Z');
const day = 86400000;
const park = {name:'a', pane:'t3:x', status:'parked', parked_at:new Date(at).toISOString(), parked_why:'Michael mentioned in agent text'};
const initial = holdSnapshot([park], '', at, {'retired:item': '1'});
same(initial.anchors, {'ledger:a': String(at)}, 'obsolete anchors of any kind pruned');
const edited = {...park, parked_at:new Date(at+day-1).toISOString()};
same([...holdSnapshot([edited], '', at+day-1, initial.anchors).threads], ['x'], 'agent held until cap');
same([...holdSnapshot([edited], '', at+day, initial.anchors).threads], [], 'editing cannot renew the cap');
same([...holdSnapshot([park], '- **Owner-held:** `x`', at+day, {}).threads], [], 'a heading cannot promote an agent park');
const owner = {...park, updated_at:park.parked_at, updated_by:'Michael'};
same([...holdSnapshot([owner], '', at+3*day, initial.anchors).threads], ['x'], 'owner park remains');
same([...holdSnapshot([{...owner,updated_at:new Date(at+1).toISOString()}], '', at+3*day, initial.anchors).threads], [], 'later owner edit does not claim the park');
same(holdSnapshot([{...owner,unparked_at:new Date(at+day).toISOString()}], '', at+3*day, initial.anchors).anchors, {}, 'released');
same([...holdSnapshot([], '- **Owner-held:** `mcp:x`', at+day, {'state:mcp:x':String(at)}).threads], ['mcp:x'], 'explicit owner hold outside the ledger');
console.log(JSON.stringify({ok:true}));
""")

    def test_hold_follows_the_park_event_across_pane_changes_and_releases(self):
        run_harness("hold-events", r"""
const { holdSnapshot } = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const day = 86400000;
const at = Date.parse('2026-12-19T00:00:00.123Z');
const iso = offset => new Date(at + offset).toISOString();
const park = {name:'work', pane:'t3:old', status:'parked', parked_at:iso(0), parked_why:'waiting',
  parked_by:'  ', updated_at:iso(0), updated_by:'Michael'};
const initial = holdSnapshot([park], '', at, {});
const explicit = {...park, owner_hold:true, updated_by:'agent', parked_why:''};
same([...holdSnapshot([explicit], '', at+45*day, {}).heldItems], ['ledger:work'], 'explicit owner field needs no prose');
const event = [{name:'work', parked_at:iso(0), owner_hold:true}];
same([...holdSnapshot([{...park,updated_by:'agent'}], '', at+45*day, {}, event).threads], ['old'], 'event-specific hold');
const moved = {...park, pane:'t3:new', updated_at:iso(10), updated_by:'Coordinator'};
for (const [row, prior] of [[moved,initial.anchors], [{...moved,parked_by:' Michael '},{}], [{...moved,owner_held:true},{}]]) {
  const snap = holdSnapshot([row], '', at+2*day, prior);
  same([...snap.threads], ['new'], 'the owner hold follows the new pane');
  same([...snap.heldItems], ['ledger:work'], 'still held for liveness');
}
const released = {...moved,status:'active',unparked_at:iso(day),parked_by:'michael'};
const note = '- **Parked:** `new`';
const paused = holdSnapshot([released], note, at+day+1, initial.anchors);
same([...paused.threads], ['new'], 'a new Coordinator hold starts after release');
same([...holdSnapshot([released], note, at+2*day+1, paused.anchors).threads], [], 'stale parked_by grants no indefinite hold');
const repark = {...moved,unparked_at:iso(day),parked_at:iso(day+1)};
same([...holdSnapshot([repark], '', at+45*day, {}, event).threads], [], 'an old command cannot grant the next park');
const fresh = holdSnapshot([repark], '', at+day+1, initial.anchors);
same([...fresh.threads], ['new'], 'a re-park after a release starts a new clock');
same([...holdSnapshot([repark], '', at+2*day+1, fresh.anchors).threads], [], 'the old owner marker does not cross events');
same([...holdSnapshot([{...repark,unparked_at:repark.parked_at}], '', at+day+1, {}).threads], [], 'equal times are released');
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
same(missingReceipts(['A','B','C','D'], [
  {action:'land',outcome:'merged',merge_sha:'A'},
  {action:'owner-override',outcome:'approved',merge_sha:'B'},
  {action:'land',outcome:'failed',merge_sha:'C'},
  {action:'owner-override',outcome:'refused',merge_sha:'D'},
]), ['C','D'], 'only successful receipts cover a commit');
console.log(JSON.stringify({ok:true}));
""")

    def test_red_main_only_card_and_wake_keep_the_fault_when_triage_sees_no_signals(self):
        run_harness("red-main-only", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const clean = script.journal['scan-recent-logs'];
const fault = watchdogMod.mainFault('dotfiles: RED  tests failed on main');
script.replayJournal = {'scan-recent-logs': {...clean, candidateCount:1, mainAlerts:1, details:fault}};
fs.writeFileSync(verdictFile, JSON.stringify({severity:'info',summary:'no signals',recommended_action:'ack'}));
const before = sends().length;
await runAsync(WD, {});
const sent = sends().slice(before).filter(row => row.stdin.includes('"watchdog-alert"'));
same([calls(triageCalls).length,asks.length,sent.length], [1,1,1], 'one triage, card and wake');
for (const text of [asks[0].opts.title, sent[0].stdin]) {
  if (!text.includes(fault) || text.includes('no signals')) fail('red main detail lost: '+text);
}
""" + WATCHDOG_END)

    def test_mixed_card_and_wake_use_only_fired_signals(self):
        run_harness("mixed-alert", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const clean = script.journal['scan-recent-logs'];
const before = sends().length;
script.replayJournal = {'scan-recent-logs': {...clean, mainAlerts:1, sourceErrors:1, candidateCount:2,
  errorsLastHour:4, readbackFailures:1, cardReadbackFailures:1, details:'dotfiles: RED tests failed\nsource-error ledger'}};
fs.writeFileSync(verdictFile, JSON.stringify({severity:'warn',summary:'no signals',recommended_action:'investigate'}));
await runAsync(WD, {});
const sent = sends().slice(before);
same([asks.length,sent.length],[1,1],'one card and one wake');
same(script.journal['semantic-triage'].summary, 'dotfiles: RED tests failed, 1 source error in the latest watchdog scan', 'journal summary');
for (const text of [asks[0].opts.title, sent[0].stdin]) {
  if (!text.includes('dotfiles: RED') || !text.includes('1 source error') || /no signals|unconfirmed|agent-check/.test(text)) fail(text);
}
""" + WATCHDOG_END)

    def test_hourly_merge_audit_against_a_local_remote(self):
        run_harness("watchdog-main-git", WATCHDOG_SETUP + r"""
reset();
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
same((await watchdogMod.scanCandidates(now)).mainAlerts, 0, 'unrecorded pre-cutover merge is excluded');
same(audits()[0].checked, 0, 'first tick pins the current tip');
process.env.WATCHDOG_MAIN_MERGE_AUDIT_SINCE = start; // ignored after activation
git('commit','-q','--allow-empty','-m','unrecorded');
same((await watchdogMod.scanCandidates(now+HOUR-1)).mainAlerts, 0, 'not due');
same(audits().length, 1, 'one audit per hour');
process.env.WATCHDOG_NOW = String(now+HOUR);
let scansAtAsk;
script.answer = () => { scansAtAsk = scans().map(r => r.mainAlerts); return 'ack'; };
const result = await runAsync(WD, {});
same([scans().pop().mainAlerts, asks.length], [1,1], 'unmatched commit opens one card');
same(scansAtAsk, [1], 'the scan that found it is on disk before the card opens');
same(audits().pop().missing, [git('rev-parse','HEAD')], 'full commit logged');
same((await watchdogMod.scanCandidates(now+2*HOUR)).mainAlerts, 0, 'same head never repeats');
reset();
same((await watchdogMod.scanCandidates(now)).mainAlerts, 2, 'explicit SHA is exclusive');
reset();
delete process.env.WATCHDOG_MAIN_MERGE_AUDIT_SINCE;
fs.writeFileSync(path.join(tmpCfg,'agent-harness/watchdog.env'), 'WATCHDOG_MAIN_MERGE_AUDIT_SINCE='+iso(HOUR)+'\n');
same((await watchdogMod.scanCandidates(now)).mainAlerts, 2, 'date includes the covered root and two uncovered commits');
same(audits().pop().checked, 3, 'ISO from watchdog.env');
""" + WATCHDOG_END)

    def test_scan_step_returns_keep_every_new_field_optional_and_the_quiet_text_out(self):
        """A run saved before a change must still resume: every key of `scan-recent-logs` `returns` after the 13 old required ones is wrapped in Schema.optionalKey.
        Generic on purpose: a future unwrapped field fails it too. Only the ids of the quiet threads are journaled."""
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
