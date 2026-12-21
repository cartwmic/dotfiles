#!/usr/bin/env python3

"""Watchdog crash, triage and journal compatibility checks.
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

    def test_only_ledger_timeouts_without_other_faults_can_be_silent(self):
        run_harness("ledger-timeout-rule", r"""
const timeout = 'source-error thread-read ledger:task-1: thread show timed out';
const scan = {details:[timeout,timeout], sourceErrors:2, readbackFailures:0, cardReadbackFailures:0,
  mainAlerts:0, agentCheckErrors:0, notifyFailures:0, cardNoticeFailures:0};
const quiet = fields => watchdogMod.onlyLedgerTimeouts({...scan, ...fields});
same(quiet({}), true, 'repeated ledger reads');
same(quiet({sourceErrors:1,details:[timeout]}), true, 'isolated timeout');
for (const key of ['agentCheckErrors','workflowFailures','crashedRuns','notifyFailures','traceErrors',
  'planeSyncFailures','planeSyncStale','linksExpiring','missedWakes','incompleteApprovals','mainAlerts',
  'stalledThreads','threadCheckFailures','orphanSubagents','stewardFaults','livenessFlagged','readbackFailures',
  'cardNoticeFailures','sourceErrors']) same(quiet({[key]:1}), false, key);
for (const other of ['source-error ledger: thread show timed out', 'source-error thread-read other: thread show timed out',
                     timeout+' later', 'source-error thread-read ledger:task-1: permission denied']) {
  same(quiet({details:[timeout,other]}), false, other);
}
console.log(JSON.stringify({ok:true}));
""")

    def test_ledger_timeout_ticks_log_info_but_mixed_and_escalated_scans_alert(self):
        run_harness("ledger-timeout-ticks", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const clean = script.journal['scan-recent-logs'];
const details = [1,2,3,1,2,3].map(id => 'source-error thread-read ledger:task-'+id+': thread show timed out').join('\n');
const tick = async (extra={}, severity='info', action='ack') => {
  script.replayJournal = {'scan-recent-logs': {...clean, candidateCount:6, sourceErrors:6, details, ...extra}};
  fs.writeFileSync(verdictFile, JSON.stringify({...okVerdict, severity, recommended_action:action}));
  return (await runAsync(WD, {})).result.outcome;
};
const before = sends().length;
same(await tick({candidateCount:1, sourceErrors:1, details:details.split('\n')[0]}), 'info-logged', 'single ledger timeout');
same(await tick(), 'info-logged', 'ledger timeouts alone');
same(await tick({readbackFailures:1,cardReadbackFailures:1,cardNoticeFailures:1}), 'info-logged', 'previous card receipt');
same([asks.length, sends().length-before, wdRows().filter(r => r.outcome==='info-logged').length], [0,0,3], 'silent ticks');
same(await tick({details:details.replace('thread show timed out','permission denied')}), 'alerted:ack', 'mixed source errors');
same(await tick({workflowFailures:1}), 'alerted:ack', 'workflow failure');
same(await tick({readbackFailures:1}), 'alerted:ack', 'unrelated missing receipt');
same(await tick({}, 'critical'), 'alerted:ack', 'escalation');
same(await tick({}, 'info', 'investigate'), 'alerted:ack', 'follow-up requested');
same(asks.map(a => a.name), Array(5).fill('watchdog-alert'), 'real alerts');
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
console.log(JSON.stringify({ok:true}));
""")

    def test_distinct_private_failure_details_open_separate_cards_while_waiting(self):
        run_harness("watchdog-private-failures", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
script.suspendAt = name => name === 'watchdog-alert';
const before = sends().length;
const failure = {workflow:'change',stage:'end',outcome:'turn-failed',utc:iso(1000)};
writeJsonl(wfLog, [{...failure,detail:'private-first'}]);
const first = await runUntilSuspended(WD, {});
same(first.suspended, true, 'first failure waits');
const firstScan = script.journal['scan-recent-logs'];
const card = script.openCards[0];
fs.writeFileSync(openQuestionsFile, JSON.stringify([{runId:first.runId,name:card.name,request:card.opts}]));
fs.appendFileSync(wfLog, JSON.stringify({...failure,detail:'private-second'})+'\n');
const second = await runUntilSuspended(WD, {});
same(second.suspended, true, 'different failure also waits');
same(scans().map(r => r.workflowFailures), [1,1], 'each failure counted once');
same(script.openCards.map(c => c.name), ['watchdog-alert','watchdog-alert'], 'two cards');
same(sends().slice(before).map(s => s.args[2]), ['coord-thread','coord-thread'], 'two notices');
const other = script.openCards[1];
same(other.opts.title, card.opts.title, 'same public description');
same(other.opts.data.fingerprint === card.opts.data.fingerprint, false, 'different failure identities');
const scan = script.journal['scan-recent-logs'];
same([firstScan.failureIds.length,scan.failureIds.length], [1,1], 'one ID per counted failure');
same(firstScan.failureIds[0] === scan.failureIds[0], false, 'different details have different IDs');
const output = [script.openCards,firstScan,scan,logRows().filter(r => r.workflow === WD),sends().slice(before)];
same(JSON.stringify(output).includes('private-'), false, 'watchdog output excludes private details');

// Replay against a pre-upgrade card with the same public description but no saved failure IDs.
const oldScan = {...firstScan};
delete oldScan.failureIds;
const saved = {run:{workflow:WD,status:'waiting'},steps:[{name:'scan-recent-logs',result:oldScan}]};
process.env.WATCHDOG_T3_BIN = fakeBin('show-old-failure', `echo '${JSON.stringify(saved)}'`);
fs.writeFileSync(openQuestionsFile, JSON.stringify([{runId:first.runId,name:card.name,request:{title:card.opts.title}}]));
script.replayJournal = {'scan-recent-logs':scan};
const rows = wdRows().length;
same((await runUntilSuspended(WD, {})).suspended, true, 'ambiguous legacy failure opens a card');
same([script.openCards.length,sends().length-before], [3,3], 'one additional card and notice');
const lookup = wdRows().slice(rows).filter(r => r.outcome.startsWith('dedup'));
same(lookup.map(r => r.outcome), ['dedup-unavailable'], 'ambiguity stops the lookup');
same(lookup[0].detail.includes('ambiguous-legacy-scan'), true, 'upgrade reason logged');

const later = Date.now() + 3*HOUR;
fs.appendFileSync(wfLog, JSON.stringify({...failure,utc:new Date(later).toISOString(),detail:'private-second'})+'\n');
same((await watchdogMod.scanCandidates(later)).failureIds, scan.failureIds, 'same ID after the failure re-arms');
""" + WATCHDOG_END)

    def test_waiting_alert_suppresses_only_matching_wake_and_card_until_expiry(self):
        run_harness("waiting-watchdog-alert", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const scan = {...script.journal['scan-recent-logs'], candidateCount:1, sourceErrors:1, details:'source-error ledger: unavailable'};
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
script.replayJournal = {'scan-recent-logs':{...scan,details:'source-error coordinator: cannot read STATE.md'}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'different failure with identical counts');
script.replayJournal = {'scan-recent-logs':{...scan,workflowFailures:1,candidateCount:2}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'different counts with identical details');
same([asks.length, sends().length-before], [2,3], 'both distinct faults open cards and send notices');
fs.writeFileSync(openQuestionsFile, '[]');
script.replayJournal = journal;
script.timeoutAsks.add(card.name);
same((await runAsync(WD, {}, first.runId)).result.outcome, 'alert-timeout', 'expiry');
same(wdRows().at(-1).outcome, 'alert-timeout', 'expiry logged');
same(sends().length-before, 3, 'resuming does not resend');
script.timeoutAsks.clear();
fs.writeFileSync(verdictFile, JSON.stringify(okVerdict));
script.replayJournal = {'scan-recent-logs':scan};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'expired alert no longer blocks');
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'answered alert no longer blocks');
// A pre-upgrade card has no fingerprint. Its summary alone cannot identify the failed source.
const saved = {run:{workflow:WD,status:'waiting'},steps:[{name:'scan-recent-logs',result:scan}]};
process.env.WATCHDOG_T3_BIN = fakeBin('show-legacy', `[ "$*" = "workflow show old --json" ] || exit 1\necho '${JSON.stringify(saved)}'`);
fs.writeFileSync(openQuestionsFile, JSON.stringify([{runId:'old',name:card.name,request:{title:card.opts.title}}]));
same((await runAsync(WD, {})).result.outcome, 'deduped', 'matching legacy scan');
const other = {...saved, steps:[{name:'scan-recent-logs',result:{...scan,details:'source-error ledger: bad data'}}]};
process.env.WATCHDOG_T3_BIN = fakeBin('show-both', `case "$3" in
  other) echo '${JSON.stringify(other)}' ;;
  old) echo '${JSON.stringify(saved)}' ;;
  *) exit 1 ;; esac`);
fs.writeFileSync(openQuestionsFile, JSON.stringify(['other','old'].map(runId => ({runId,name:card.name,request:{title:card.opts.title}}))));
same((await runAsync(WD, {})).result.outcome, 'deduped', 'only the second legacy scan matches');
same(wdRows().at(-1).matchedRunId, 'old', 'matched second legacy card');
same(wdRows().filter(r => r.outcome==='dedup-legacy-skip').at(-1).detail, 'different scan', 'distinct scan logged');
fs.writeFileSync(openQuestionsFile, JSON.stringify([{runId:'old',name:card.name,request:{title:'NOT NOTIFIED: '+card.opts.title}}]));
same((await runAsync(WD, {})).result.outcome, 'deduped', 'legacy notice failure prefix');
script.replayJournal = {'scan-recent-logs':scan, 'semantic-triage':{...verdict,ok:false,detail:'triage timed out'}};
same((await runAsync(WD, {})).result.outcome, 'deduped', 'same legacy evidence despite failed triage');
script.replayJournal = {'scan-recent-logs':{...scan,details:'source-error ledger: invalid JSON'}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'different legacy evidence');
fs.writeFileSync(openQuestionsFile, 'unavailable');
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'an unreadable list cannot silence an alert');
const unavailable = () => wdRows().filter(r => r.outcome==='dedup-unavailable').at(-1).detail;
same(/SyntaxError|JSON/.test(unavailable()), true, 'malformed question list diagnosed');
fs.rmSync(openQuestionsFile);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'missing list cannot silence an alert');
same(/ENOENT/.test(unavailable()), true, 'file error distinguished from malformed JSON');
const long = {...scan, sourceErrors:0, mainAlerts:1, details:'dotfiles: RED '+ 'x'.repeat(300)};
script.replayJournal = {'scan-recent-logs':long};
const prior = {...saved, steps:[{name:'scan-recent-logs',result:long}]};
process.env.WATCHDOG_T3_BIN = fakeBin('show-long', `echo '${JSON.stringify(prior)}'`);
const title = ('NOT NOTIFIED: Watchdog [warn, suggests investigate]: '+long.details).slice(0,280);
fs.writeFileSync(openQuestionsFile, JSON.stringify([{runId:'long',name:card.name,request:{title}}]));
same((await runAsync(WD, {})).result.outcome, 'deduped', 'prefix counts toward the 280-character display limit');
script.replayJournal = {'scan-recent-logs':{...long,workflowFailures:1,candidateCount:2}};
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'truncated legacy title hides a different count');
""" + WATCHDOG_END)

    def test_open_alerts_validate_the_entire_list_before_accepting_a_match(self):
        run_harness("watchdog-open-alerts", r"""
const assert = require('node:assert/strict');
const match = questions => watchdogMod.matchOpenAlerts(questions, 'key');
const name = 'watchdog-alert', runId = 'first', request = {data:{fingerprint:'key'}};
const matching = {name,runId,request};
const legacy = {name,runId:'old',request:{title:'Watchdog'}};
same(match([{name:'other'},legacy,matching]), {matchedRunId:runId,legacy:[{runId:'old',title:'Watchdog'}]}, 'valid list');
same(match([{name,runId,request:{data:{fingerprint:'other'}}}]).matchedRunId, undefined, 'different evidence');
assert.throws(() => match({}), /array/);
for (const bad of [42,null,[],{},{name:null},{name:1}]) {
  assert.throws(() => match([bad,matching]), /name/);
}
assert.throws(() => match([matching,42]), /name/);
for (const id of [undefined,null,'','  ',42]) {
  assert.throws(() => match([{name,runId:id,request},matching]), /runId/);
}
for (const value of [undefined,null,[],42,'text']) {
  assert.throws(() => match([{name,runId,request:value},matching]), /request/);
}
for (const data of [null,[],42,'text']) {
  assert.throws(() => match([{name,runId,request:{data}},matching]), /data/);
}
for (const fingerprint of [null,[],{},42,false]) {
  assert.throws(() => match([{name,runId,request:{data:{fingerprint}}},matching]), /fingerprint/);
}
assert.throws(() => match([{name,runId,request:{}},matching]), /title/);
console.log(JSON.stringify({ok:true}));
""")

    def test_legacy_lookup_distinguishes_malformed_runs_from_readable_skips(self):
        run_harness("watchdog-legacy-run", r"""
const assert = require('node:assert/strict');
const skip = shown => watchdogMod.legacySkipReason(shown, 'key');
const waiting = {workflow:'watchdog-hourly',status:'waiting'};
for (const bad of [null,42,[],{}]) assert.throws(() => skip({run:bad,steps:[]}), /run object|workflow/);
for (const key of ['workflow','status']) {
  for (const value of [undefined,null,1,'','  ']) {
    assert.throws(() => skip({run:{...waiting,[key]:value},steps:[]}), /workflow and status/);
  }
}
for (const steps of [undefined,null,{}]) assert.throws(() => skip({run:waiting,steps}), /array of steps/);
assert.throws(() => skip({run:waiting,steps:[]}), /scan details/);
same(skip({run:{...waiting,workflow:'other'},steps:[]}), 'different workflow', 'unrelated run');
same(skip({run:{...waiting,status:'completed'},steps:[]}), 'run no longer waiting', 'completed run');
const original = {enabled:true, errorsLastHour:0, workflowFailures:0, crashedRuns:1, notifyFailures:0,
  traceErrors:0, planeSyncFailures:0, planeSyncStale:0, linksExpiring:0, missedWakes:0, incompleteApprovals:0,
  candidateCount:1, details:'failure'};
const fingerprint = watchdogMod.alertFingerprint('1 crashed run in the latest watchdog scan', ['failure']);
const compare = (result, expected=fingerprint) => watchdogMod.legacySkipReason({run:waiting,steps:[{name:'scan-recent-logs',result}]}, expected);
same(compare(original), undefined, 'old scans omit optional counts');
assert.throws(() => compare({...original,workflowFailures:1}), /ambiguous-legacy-scan/);
for (const failureIds of [undefined,[]]) same(compare({...original,failureIds}), undefined, 'no failure IDs');
const failure = {...original,crashedRuns:0,workflowFailures:1};
const expected = watchdogMod.alertFingerprint('1 workflow failure in the latest watchdog scan', ['failure'], ['one']);
same(compare({...failure,failureIds:['one']}, expected), undefined, 'same failure ID');
same(compare({...failure,failureIds:['other']}, expected), 'different scan', 'saved failure IDs affect matching');
for (const [workflowFailures,failureIds] of [[1,[]],[0,['other']],[2,['one']]]) {
  assert.throws(() => compare({...failure,workflowFailures,candidateCount:workflowFailures,failureIds}), /invalid scan failureIds count/);
}
for (const failureIds of [null,'bad',{},[1],[''],['  ']]) {
  assert.throws(() => compare({...original,failureIds}), /failureIds/);
}
for (const bad of [null,[],42,{...original,details:42}]) assert.throws(() => compare(bad), /scan details/);
const required = Object.keys(original).filter(key => typeof original[key] === 'number');
const optional = ['mainAlerts','stalledThreads','threadCheckFailures','orphanSubagents','stewardFaults',
  'sourceErrors','livenessSources','livenessItems','livenessFlagged','readbackFailures',
  'cardReadbackFailures','cardNoticeFailures','noticeCut'];
for (const key of required) {
  const missing = {...original};
  delete missing[key];
  assert.throws(() => compare(missing), new RegExp(key));
}
for (const key of optional) same(compare({...original,[key]:undefined}), undefined, key+' defaults to zero');
for (const key of [...required,...optional]) {
  for (const value of [null,'1',true,-1,1.5,NaN,Infinity,{},[]]) {
    assert.throws(() => compare({...original,[key]:value}), new RegExp(key));
  }
}
console.log(JSON.stringify({ok:true}));
""")

    def test_unreadable_alert_lookup_never_suppresses_a_card_or_coordinator_notice(self):
        run_harness("watchdog-unreadable-alert", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const scan = {...script.journal['scan-recent-logs'], candidateCount:1, workflowFailures:1, failureIds:['one'], details:'change end turn-failed'};
script.replayJournal = {'scan-recent-logs':scan};
await runAsync(WD, {});
const {name,opts} = asks[0];
const legacy = runId => ({runId,name,request:{title:opts.title}});
const saved = {run:{workflow:WD,status:'waiting'},steps:[{name:'scan-recent-logs',result:scan}]};
const showFile = path.join(tmpRoot,'first-run.json');
delete process.env.WATCHDOG_T3_QUESTIONS_FILE;
process.env.WATCHDOG_T3_BIN = fakeBin('lookup', `case "$*" in
  "workflow questions --json") cat '${openQuestionsFile}' ;;
  "workflow show first --json") cat '${showFile}' ;;
  "workflow show matching --json") echo '${JSON.stringify(saved)}' ;;
  *) exit 1 ;; esac`);
const check = async (label, questions) => {
  fs.writeFileSync(openQuestionsFile, JSON.stringify(questions));
  const rows = wdRows().length, sent = sends().length, opened = asks.length;
  same((await runAsync(WD, {})).result.outcome, 'alerted:ack', label);
  same(wdRows().slice(rows).map(r => r.outcome).filter(o => o.startsWith('dedup')), ['dedup-unavailable'], label+' logged');
  same(asks.slice(opened).map(a => a.name), ['watchdog-alert'], label+' card');
  same(sends().slice(sent).map(s => s.args[2]), ['coord-thread'], label+' Coordinator notice');
};
const matching = {name,runId:'matching',request:opts};
fs.writeFileSync(openQuestionsFile, JSON.stringify([{name:'other'},matching]));
same((await runAsync(WD, {})).result.outcome, 'deduped', 'valid match through the CLI');
same(wdRows().at(-1).matchedRunId, 'matching', 'matching run logged');
await check('malformed question before a match', [42,matching]);
const pair = [legacy('first'),legacy('matching')];
await check('failed first lookup before a match', pair);
fs.writeFileSync(showFile, JSON.stringify({...saved,steps:[{name:'scan-recent-logs',result:{...scan,mainAlerts:null}}]}));
await check('null mainAlerts before a match', pair);
fs.writeFileSync(showFile, JSON.stringify({...saved,steps:[{name:'scan-recent-logs',result:{...scan,failureIds:[]}}]}));
await check('empty failure IDs before a match', pair);
for (const run of [{workflow:' ',status:'waiting'},{workflow:WD,status:''}]) {
  fs.writeFileSync(showFile, JSON.stringify({...saved,run}));
  await check('blank run field before a match '+JSON.stringify(run), pair);
}
fs.writeFileSync(showFile, JSON.stringify({...saved,run:{workflow:WD,status:'completed'}}));
const unrelated = {...legacy('unrelated'),request:{title:'Other alert'}};
fs.writeFileSync(openQuestionsFile, JSON.stringify([unrelated,...pair]));
same((await runAsync(WD, {})).result.outcome, 'deduped', 'readable skips permit the later match');
same(wdRows().at(-1).matchedRunId, 'matching', 'second legacy run matched through the CLI');
same(wdRows().filter(r => r.outcome==='dedup-legacy-skip').map(r => [r.legacyRunId,r.detail]),
     [['unrelated','title mismatch'],['first','run no longer waiting']], 'legacy skips explained');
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
process.env.WATCHDOG_T3_BIN = fakeBin('unreadable-thread', 'exit 2');
const unknown = await watchdogMod.scanCandidates(now);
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
const result = await runAsync(WD, {});
same([scans().pop().mainAlerts, asks.length], [1,1], 'unmatched commit opens one card');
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
