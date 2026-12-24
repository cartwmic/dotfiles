#!/usr/bin/env python3
"""A relay notice whose send did not end within the 180 s wait. ask-owner reads T3's stored reply once, right then (ask-owner.ts `storedRelayReply`).
A reply that comes later is settled by the watchdog's later check (watchdog-scan.ts `settleQueuedRelays`).

    python3 tests/t3-workflows/test_late_relay_notice.py
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_lib import REPO, WATCHDOG_END, WATCHDOG_SETUP, run_harness  # noqa: E402

SETUP = WATCHDOG_SETUP + r"""
reset();
fs.mkdirSync(opsDir, {recursive: true});
const MIN = 60_000;
// A reply exactly as T3 stored it for the real relay thread on 22 December 2026. The answer is one level down, in `value`.
const REAL = {value: {status: 'relayed', error: '', nonce: 'c64bf78e-d888-4b95-88b6-bd8da5a11b93'}, submittedAt: '2026-12-22T15:01:44.534Z'};
const NONCE = REAL.value.nonce;
const reply = (value) => ({...REAL, value: {...REAL.value, ...value}});
// A notice ask-owner stopped waiting for, sent `ago` ms ago.
const queued = (nonce, ago, about) => ({utc: iso(ago - 3 * MIN), workflow: 'change', run: 'r1', stage: 'ask-owner', outcome: 'relay-queued-timeout',
  detail: 'no relay reply within 180 s; the notice may still arrive', nonce, sentAt: iso(ago), relayThreadId: 'relay-thread', route: 'relay', ...about});
const RUN_END = {runOutcome: 'completed'};
const GATE = {['ask']: 'approve-x'};
// The healthy scratch database, with the relay thread's runs shown beside its own (made once for each scenario). Each run is [thread, output, running]; an output of undefined is a turn that ended with no reply, and
// `running` a turn T3 has not completed.
const repliesDb = path.join(tmpRoot, 'replies.sqlite');
const emptyReplies = path.join(tmpRoot, 'replies-empty.sqlite');
const relayRuns = (...runs) => {
  if (!fs.existsSync(emptyReplies)) {
    fs.copyFileSync(t3DbFile, emptyReplies);
    execFileSync('sqlite3', ['-bail', emptyReplies], {input: `ALTER TABLE orchestration_v2_projection_runs RENAME TO healthy_runs;
CREATE TABLE relay_runs(thread TEXT, payload TEXT, status TEXT, completed TEXT);
CREATE VIEW orchestration_v2_projection_runs AS SELECT run_id, thread_id, status, completed_at, ordinal, requested_at, '{}' payload_json FROM healthy_runs
 UNION ALL SELECT 'relay-' || rowid, thread, status, completed, rowid, '2026-01-01T00:00:00.000Z', payload FROM relay_runs;`});
  }
  fs.copyFileSync(emptyReplies, repliesDb);
  const rows = runs.map(([thread, output, running]) => [thread, JSON.stringify({output}), running ? 'running' : 'completed', running ? null : '2026-01-01T00:00:00.000Z']);
  const script = rows.map((r) => `INSERT INTO relay_runs VALUES (${r.map(sqlq).join(', ')});`).join('\n');
  if (!runT3Script(repliesDb, script)) execFileSync('sqlite3', ['-bail', repliesDb], {input: script});
  process.env.WATCHDOG_T3_DB = repliesDb;
};
const RELAY = 'relay-thread';
const settling = () => logRows().filter(r => r.stage === 'ask-owner' && r.workflow === 'change' && r.outcome !== 'relay-queued-timeout');
const scan = async () => { await runAsync(WD, {}); return scans().pop(); };
"""


class LateNotice(unittest.TestCase):
    broken = ""  # BrokenOnPurpose sets this: JS that serves one source file with one rule broken

    def pure(self, name, body):
        run_harness(name, body, before=self.broken)

    def scenario(self, name, body):
        self.pure(name, SETUP + body + WATCHDOG_END)


class LateReply(LateNotice):
    def test_a_late_relayed_reply_clears_the_notice_once(self):
        self.scenario("late-relayed", r"""
relayRuns([RELAY, undefined], [RELAY, REAL], [RELAY, reply({nonce: 'n-gate'})]);
writeJsonl(wfLog, [queued(NONCE, 31 * MIN, RUN_END), queued('n-gate', 4 * MIN, GATE)]);
const row = await scan();
same(settling().map(r => [r.outcome, r.nonce, r.run, r.route, r.runOutcome, r['ask'], r.detail]),
     [['run-end-notified', NONCE, 'r1', 'relay', 'completed', undefined, undefined], ['relay-confirmed', 'n-gate', 'r1', 'relay', undefined, 'approve-x', undefined]], 'both cleared');
same(settling().map(r => Math.floor(r.waitMs / MIN)), [31, 4], 'the wait is measured from the send');
same([row.notifyFailures, row.workflowFailures], [0, 0], 'nothing is counted as failed');
await scan();
same(settling().length, 2, 'settled once');
""")

    def test_an_error_reply_is_a_failure_at_once(self):
        self.scenario("late-error", r"""
relayRuns([RELAY, reply({status: 'failed', error: 'Thread not found'})]);
writeJsonl(wfLog, [queued(NONCE, 4 * MIN, RUN_END)]);
const row = await scan();
same(settling().map(r => [r.outcome, r.nonce, r.runOutcome, r.detail]), [['notify-failed', NONCE, 'completed', 'relay reply: Thread not found']], 'failed before the 30 minutes');
same(row.notifyFailures, 1, 'counted by the same scan');
""")

    def test_a_steward_finding_whose_reply_never_comes_is_lost(self):
        self.scenario("late-finding", EARLY + r"""
reset();
commands = [];
await globals.__loadHarnessFile('workflow_clients/ask-owner.ts').sendRunEndNotice(waitsWith(() => relayRuns([RELAY, undefined])), 'steward-board-grooming', {...ctx, run: 'run-7'}, {outcome: 'flagged', message: 'a finding'});
same(rows().map(r => [r.outcome, r.runOutcome, r.run]), [['relay-queued-timeout', 'flagged', 'run-7']], 'no reply in time');
writeJsonl(wfLog, rows().map(r => ({...r, sentAt: iso(31 * MIN)})));
process.env.ASK_OWNER_T3_BIN = t3Path; // what the watchdog sends now goes through
fs.rmSync(path.join(opsDir, 'coordinator-relay-thread-id'));
const row = await scan();
same(rows().filter(r => r.workflow === 'steward-board-grooming').map(r => [r.outcome, r.runOutcome, r.run]).pop(), ['notify-failed', 'flagged', 'run-7'], 'lost after 30 minutes');
same(row.notifyFailures, 1, 'counted by the same scan');
""")

    def test_no_reply_is_a_failure_after_30_minutes_and_not_before(self):
        self.scenario("late-none", r"""
// None of these is this notice's reply: a turn with no reply, another nonce, and the right nonce in another thread.
relayRuns([RELAY, undefined], [RELAY, REAL], ['chat-live', reply({nonce: 'n-gate'})]);
writeJsonl(wfLog, [queued('n-gate', 29 * MIN, GATE)]);
await scan();
same(settling(), [], 'still open at 29 minutes');
writeJsonl(wfLog, [queued('n-gate', 31 * MIN, GATE)]);
const row = await scan();
same(settling().map(r => [r.outcome, r.nonce, r['ask'], r.detail]), [['notify-failed', 'n-gate', 'approve-x', 'no relay reply within 30 minutes']], 'failed at 31 minutes');
same(row.notifyFailures, 1, 'counted by the same scan');
await scan();
same(settling().length, 1, 'settled once');
""")

    def test_a_notice_is_settled_however_much_was_logged_after_it(self):
        self.scenario("late-long-log", r"""
relayRuns([RELAY, REAL]);
writeJsonl(wfLog, [queued(NONCE, 31 * MIN, RUN_END), ...Array(4300).fill({utc: iso(20 * MIN), workflow: 'other', stage: 'x', outcome: 'done', detail: 'd'.repeat(1000)})]);
if (fs.statSync(wfLog).size < 4.2 * 1024 * 1024) fail('the log is too short for this test');
await scan();
same(settling().map(r => [r.outcome, r.nonce]), [['run-end-notified', NONCE]], 'settled');
""")

    def test_settling_a_notice_does_not_hide_a_missed_wake(self):
        """A schedule of every 30 minutes that logged last 50 minutes ago is overdue (the limit is 45), whatever the watchdog writes about its notice now."""
        self.scenario("late-missed-wake", r"""
process.env.STEWARD_HOSTNAME = 'agent-host';
const name = 'steward-token-burn-rate';
const last = {...queued(NONCE, 53 * MIN, RUN_END), workflow: name};
relayRuns([RELAY, REAL]);
for (const [what, db, written] of [['settled', repliesDb, 'run-end-notified'], ['a failed read', path.join(tmpRoot, 'no-such.sqlite'), 'relay-read-error']]) {
  reset();
  process.env.WATCHDOG_T3_DB = db;
  writeJsonl(wfLog, [last]);
  const row = await scan();
  same(logRows().filter(r => r.workflow === name).map(r => r.outcome), ['relay-queued-timeout', written], `${what}: the row is written`);
  same([row.missedWakes, row.detail.includes(`missed wake: ${name} has not logged since ${last.utc}`)], [1, true], `${what}: the missed wake is reported`);
}
""")


EARLY = r"""
// `t3 thread send --wait` returns when the relay's turn ends, which can be long after its reply. This stand-in never returns, so the real runner kills it (after 0.2 seconds here, for the 180).
const bin = path.join(tmpRoot, 't3-waits');
fs.writeFileSync(bin, "#!/bin/sh\ntrap 'exit 130' TERM\ncat > /dev/null\nwhile :; do sleep 0.1; done\n", {mode: 0o755});
process.env.ASK_OWNER_T3_BIN = bin;
fs.writeFileSync(path.join(opsDir, 'coordinator-thread-id'), 'coord-thread');
fs.writeFileSync(path.join(opsDir, 'coordinator-relay-thread-id'), `${RELAY}\nenv-remote\n`);
const {makeAskOwner, endNoticeOnce} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const {runCommand} = globals.__loadHarnessFile('agent_check/intent-check.ts');
const ctx = {run: 'r1', threadId: 'coord-thread', threadSource: 'env'};
let nonce;
let commands; // what was run for one notice
// Before each wait, `store(nonce)` puts in the database what T3 holds when the wait runs out.
const waitsWith = (store) => async (b, args, opts) => {
  commands.push(args[0] === 'thread' ? 'send' : 'read');
  if (args[0] !== 'thread') return runCommand(b, args, opts);
  nonce = /^NONCE: (.*)$/m.exec(opts.input)[1];
  store(nonce);
  return runCommand(b, args, {...opts, timeout: 200});
};
const LATE = 'no relay reply within 180 s; the notice may still arrive';
const rows = () => logRows().filter(r => r.stage === 'ask-owner');
// The one early read of each timeout is on one row, with the marker and the wait.
const early = () => rows().filter(r => r.earlyRead !== undefined).map(r => [r.outcome, r.earlyRead, r.nonce === nonce, r.waitMs >= 200 && r.waitMs < 60_000]);
const askOnce = async (store) => {
  commands = [];
  seenSteps = new Set();
  const asker = makeAskOwner(T3, {Effect, Schema, runCommand: waitsWith(store)}, {workflow: 'change'});
  await runEffectSync(Effect.gen(function* () { return yield* asker.askOwner('approve-x', {title: 'Approve X?', choices: []}, ctx); }));
  same(commands, ['send', 'read'], 'one send and one read');
};
const ask = async (store) => {
  reset();
  await askOnce(store);
  return [rows().map(r => [r.outcome, r.notified ?? r.detail, r.route]).slice(0, -1), asks[0].opts.title.split('\n')[0]];
};
// Landing sends its end notice through this, and keeps the result in a record of its own.
const land = async (id, store) => {
  reset();
  commands = [];
  const res = await endNoticeOnce(waitsWith(store), 'land', id, ctx, {outcome: 'landed'});
  same(commands, ['send', 'read'], 'one send and one read');
  return [res.ok, rows().map(r => r.outcome), logRows().find(r => r.outcome === 'notify-confirmed').state];
};
"""


class EarlyRead(LateNotice):
    """The reply is already stored when the wait runs out, because the relay's turn is still running."""

    def test_a_stored_relayed_reply_counts_as_sent(self):
        self.scenario("early-relayed", EARLY + r"""
const store = (n) => relayRuns([RELAY, REAL], [RELAY, reply({nonce: n}), true]);
same(await ask(store), [[['ask-notified', true, 'relay']], 'Approve X?'], 'an ask: sent, and the card does not say NOT NOTIFIED');
same(early(), [['ask-notified', 'answered', true, true]], 'an ask: the row says how');
same(await land('land-early-1', store), [true, ['run-end-notified'], 'notified'], 'landing: sent');
same(early(), [['run-end-notified', 'answered', true, true]], 'landing: the row says how');
""")

    def test_a_stored_error_reply_fails_at_once(self):
        self.scenario("early-error", EARLY + r"""
const store = (n) => relayRuns([RELAY, reply({nonce: n, status: 'failed', error: 'Thread not found'}), true]);
same((await ask(store))[0], [['notify-failed', 'relay reply: Thread not found', 'relay'], ['ask-notified', false, 'relay']], 'an ask');
same(early(), [['notify-failed', 'answered', true, true]], 'an ask: the row says how');
same(await land('land-early-2', store), [false, ['notify-failed'], 'send-not-ok'], 'landing');
""")

    def test_no_stored_reply_or_a_failed_read_stays_open_for_the_later_check(self):
        self.scenario("early-none", EARLY + r"""
const missing = path.join(tmpRoot, 'no-such.sqlite');
for (const [what, store, found] of [
  ['no reply', () => relayRuns([RELAY, undefined], [RELAY, REAL]), /^none$/],
  ['a failed read', () => { process.env.WATCHDOG_T3_DB = missing; }, /^failed: ./],
]) {
  same(await ask(store), [[['relay-queued-timeout', LATE, 'relay'], ['ask-notified', false, 'relay']], `NOT NOTIFIED: ${LATE}`], `${what}: an ask`);
  same([rows()[0].nonce, rows()[0].relayThreadId], [nonce, RELAY], `${what}: what the later check needs`);
  same(early().map(([outcome, read, ...rest]) => [outcome, found.test(read), ...rest]), [['relay-queued-timeout', true, true, true]], `${what}: the row says so`);
  same(await land('land-' + what.replaceAll(' ', '-'), store), [false, ['relay-queued-timeout'], 'send-not-ok'], `${what}: landing`);
}
same(fs.existsSync(missing), false, 'the read does not create a database');
""")


class WholeWay(LateNotice):
    def test_what_the_sender_queued_is_settled_by_the_scan_when_the_reply_comes(self):
        self.scenario("late-whole-way", EARLY + r"""
const {sendRunEndNotice} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const none = () => relayRuns([RELAY, REAL]);
await askOnce(none);
const asked = nonce;
commands = [];
await sendRunEndNotice(waitsWith(none), 'change', ctx, {outcome: 'completed'});
const ended = nonce;
const before = rows().length;
await scan();
same(rows().length, before, 'no reply yet: both stay open');
relayRuns([RELAY, reply({nonce: asked})], [RELAY, reply({nonce: ended}), true]);
await scan();
const settled = rows().slice(before);
same(settled.length, 2, 'one row for each');
const about = (n) => settled.filter(r => r.nonce === n).map(r => [r.outcome, r.run, r['ask'], r.runOutcome, r.loggedBy, r.waitMs >= 200 && r.waitMs < 60_000]);
same([about(asked), about(ended)], [[['relay-confirmed', 'r1', 'approve-x', undefined, 'watchdog', true]], [['run-end-notified', 'r1', undefined, 'completed', 'watchdog', true]]], 'both settled');
""")


OUTAGE = r"""
const failedRead = (nonce) => ({...queued(nonce, 0, RUN_END), outcome: 'relay-read-error', loggedBy: 'watchdog'});
const opened = (nonce, about, failed) => [queued(nonce, 2 * HOUR, about), ...Array(failed).fill(failedRead(nonce))];
const append = (rows) => fs.appendFileSync(wfLog, rows.map(r => JSON.stringify(r) + '\n').join(''));
// One scan that cannot read the replies: [the notices its row names, crashed runs, a reason in the details, messages to the Coordinator about it, lost notices]; then the new failed reads of each notice.
const outage = async (nonces) => {
  process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'no-such.sqlite');
  const [before, sentBefore] = [logRows().length, sends().length];
  const row = await scan();
  const fresh = logRows().slice(before).filter(r => r.outcome === 'relay-read-error');
  return [[[row.relayUnreadable ?? []].flat().sort(), row.crashedRuns, /cannot read the relay's replies: \S/.test(row.detail), sends().slice(sentBefore).filter(m => String(m.stdin).includes("a watchdog check does not work: cannot read the relay's replies: ")).length, row.notifyFailures],
    nonces.map(n => fresh.filter(r => r.nonce === n).length)];
};
"""


class FailedRead(LateNotice):
    def test_a_failed_read_leaves_the_notice_open_and_a_later_read_clears_it(self):
        self.scenario("late-read-error", r"""
const missing = path.join(tmpRoot, 'no-such.sqlite');
process.env.WATCHDOG_T3_DB = missing;
writeJsonl(wfLog, [queued(NONCE, 31 * MIN, RUN_END)]);
const row = await scan();
same(settling().map(r => [r.outcome, r.nonce, r.runOutcome, r.detail.startsWith("the relay's reply could not be read: sqlite3 exited ")]), [['relay-read-error', NONCE, 'completed', true]], 'its own outcome, although the 30 minutes are over');
same([row.notifyFailures, row.workflowFailures], [0, 0], 'a failed read is not a lost notice');
same(fs.existsSync(missing), false, 'the read does not create a database');
relayRuns([RELAY, REAL]);
await scan();
same(settling().map(r => r.outcome), ['relay-read-error', 'run-end-notified'], 'the next scan reads again and clears it');
""")

    def test_reads_that_keep_failing_alert_once_in_each_outage(self):
        self.scenario("late-unreadable", OUTAGE + r"""
const [a, b, c, d] = [NONCE, 'n-gate', 'n-later', 'n-last'];
const none = [[[], 0, false, 0, 0], [1, 1]];
const alert = (...nonces) => [[nonces.sort(), 1, true, 1, 0], [1, 1]];
// The second notice came later, so its own 12th failed read is two scans after the first one's.
writeJsonl(wfLog, [...opened(a, RUN_END, 10), ...opened(b, GATE, 8)]);
const first = [];
for (let i = 11; i <= 15; i += 1) first.push(await outage([a, b]));
same(first, [none, alert(a, b), none, none, none], 'the first outage: one alert at the 12th failed read, no lost notice, and one row for each notice in each scan');
relayRuns([RELAY, REAL], [RELAY, reply({nonce: b})]);
await scan();
same([a, b].map(n => settling().filter(r => r.nonce === n && r.outcome !== 'relay-read-error').map(r => r.outcome)), [['run-end-notified'], ['relay-confirmed']], 'the first good read clears both, two hours after the send');
append([...opened(c, RUN_END, 10), ...opened(d, GATE, 8)]);
const second = [];
for (let i = 11; i <= 15; i += 1) second.push(await outage([c, d]));
same(second, [none, alert(c, d), none, none, none], 'the second outage alerts again, once');
""")

    def test_a_stop_after_the_12th_failed_read_does_not_lose_the_alert(self):
        """The watchdog stopped after it logged the 12th failed read and before its scan row, so nobody was told."""
        self.scenario("late-restart", OUTAGE + r"""
writeJsonl(wfLog, opened(NONCE, RUN_END, 12));
const scansAfter = [await outage([NONCE]), await outage([NONCE])];
same(scansAfter, [[[[NONCE], 1, true, 1, 0], [1]], [[[], 0, false, 0, 0], [1]]], 'the scan after the stop alerts, and the one after it does not');
""")


class OverlappingScans(LateNotice):
    def test_two_scans_at_once_settle_a_notice_once(self):
        """Both calls list the open notice before either has read the reply."""
        self.scenario("late-overlap", r"""
const {settleQueuedRelays} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
relayRuns([RELAY, REAL]);
writeJsonl(wfLog, [queued(NONCE, 4 * MIN, RUN_END), queued('n-lost', 31 * MIN, GATE)]);
await Promise.all([1, 2].map(() => settleQueuedRelays(Date.now(), repliesDb, 'sqlite3')));
same(settling().map(r => [r.nonce, r.outcome]).sort(), [[NONCE, 'run-end-notified'], ['n-lost', 'notify-failed']], 'one row for each notice');
""")


    def test_a_report_that_lands_late_does_not_silence_the_next_outage(self):
        """Two real scans. The first cannot read and reports. The second can read and settles the notice. The first one's scan row lands before the settlement, or after it."""
        self.scenario("late-report-order", OUTAGE + r"""
const held = heldCommand('t3-held', "echo '[]'"); // `t3 environment list`, which a scan runs after it settled the notices and before it writes its row
for (const late of [false, true]) {
  reset();
  writeJsonl(wfLog, opened(NONCE, RUN_END, 11));
  process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'no-such.sqlite');
  if (late) {
    process.env.WATCHDOG_T3_BIN = held.bin;
    delete process.env.WATCHDOG_T3_ENV_LIST_FILE;
  }
  const first = runAsync(WD, {});
  await (late ? held.running() : first);
  process.env.WATCHDOG_T3_BIN = '/nonexistent/t3';
  process.env.WATCHDOG_T3_ENV_LIST_FILE = t3EnvListFile;
  relayRuns([RELAY, REAL]);
  await runAsync(WD, {});
  if (late) {
    seenSteps = new Set(); // the harness keeps the step names of one run, and the first run goes on now
    held.release();
  }
  await first;
  const order = logRows().map(r => r.relayUnreadable ? 'reported' : r.outcome === 'run-end-notified' ? 'settled' : '').filter(Boolean);
  same(order, late ? ['settled', 'reported'] : ['reported', 'settled'], 'the order of the rows');
  append(opened('n-next', GATE, 11));
  const told = [await outage(['n-next']), await outage(['n-next'])].map(([[named]]) => named.length);
  same(told, [1, 0], `the next outage is reported, once, with the first report ${late ? 'after' : 'before'} the settlement`);
}
""")


class Rules(LateNotice):
    """The decisions on their own: no file, database or command."""

    def test_what_one_read_says_about_an_open_notice(self):
        self.pure("late-verdict", r"""
const {queuedRelayVerdict: verdict} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const MIN = 60_000;
const failed = (detail) => ({state: 'failed', detail});
const relayed = {state: 'relayed', detail: ''};
for (const [read, minutes, expected, what] of [
  [{reply: {status: 'relayed', error: ''}}, 1, relayed, 'relayed'],
  [{reply: {status: 'relayed', error: ''}}, 90, relayed, 'relayed, however late'],
  [{reply: {status: 'failed', error: 'no'}}, 1, failed('relay reply: no'), 'an error at once'],
  [{}, 29.9, {state: 'open', detail: ''}, 'no reply yet'],
  [{}, 30, failed('no relay reply within 30 minutes'), 'no reply in time'],
  [{readError: 'locked'}, 1, {state: 'read-error', detail: "the relay's reply could not be read: locked"}, 'a failed read'],
  [{readError: 'locked'}, 900, {state: 'read-error', detail: "the relay's reply could not be read: locked"}, 'a failed read long after the send'],
]) same(verdict(read, minutes * MIN), expected, what);
console.log(JSON.stringify({ok: true}));
""")

    def test_when_a_read_fault_is_due(self):
        self.pure("late-due", r"""
const {relayFaultDue: due} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
for (const [failed, named, expected, what] of [
  [{}, [], false, 'no open notice'],
  [{a: 11, b: 3}, [], false, 'too few failed reads'],
  [{a: 3, b: 12}, [], true, 'the 12th failed read, none named'],
  [{a: 40}, [], true, 'more than 12, none named'],
  [{a: 12}, ['settled'], true, 'only a settled notice was named'],
  [{a: 12}, ['settled', 'a'], false, 'this notice was named'],
  [{a: 12, b: 5}, ['b'], false, 'another notice that is still open was named'],
]) same(due({open: new Map(Object.entries(failed).map(([nonce, failedReads]) => [nonce, {row: {}, failedReads}])), named: new Set(named)}), expected, what);
console.log(JSON.stringify({ok: true}));
""")

    def test_which_notices_the_log_says_were_reported(self):
        self.pure("late-named", r"""
const {foldQueuedRelays: fold} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const scanRow = (relayUnreadable) => ({action: 'watchdog-scan', relayUnreadable});
const settled = {stage: 'ask-owner', nonce: 'a', outcome: 'run-end-notified', loggedBy: 'watchdog'};
for (const [rows, expected, what] of [
  [[], [], 'an empty log'],
  [[scanRow(undefined)], [], 'a scan that did not report'],
  [[scanRow(['a', 'b']), scanRow(['c'])], ['a', 'b', 'c'], 'two reports'],
  [[scanRow(['a']), settled], ['a'], 'settled after the report'],
  [[settled, scanRow(['a'])], ['a'], 'settled before the report'],
]) same([...fold(rows).named], expected, what);
console.log(JSON.stringify({ok: true}));
""")

    def test_which_notices_in_the_log_are_open(self):
        self.pure("late-open", r"""
const {foldQueuedRelays} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const row = (nonce, outcome, stage = 'ask-owner') => ({stage, outcome, nonce, ...(outcome === 'relay-queued-timeout' ? {} : {loggedBy: 'watchdog'})});
const {open} = foldQueuedRelays([
  row('waiting', 'relay-queued-timeout'), row('waiting', 'relay-read-error'), row('waiting', 'relay-read-error'),
  row('lost', 'relay-queued-timeout'), row('lost', 'notify-failed'),
  row('ended', 'relay-queued-timeout'), row('ended', 'run-end-notified'),
  row('asked', 'relay-queued-timeout'), row('asked', 'relay-read-error'), row('asked', 'relay-confirmed'),
  row('other', 'relay-queued-timeout', 'end'), row(undefined, 'relay-queued-timeout'), row('cut', 'relay-read-error'),
  row('sent', 'relay-queued-timeout'), {...row('sent', 'ask-notified'), loggedBy: undefined},
]);
same([...open].map(([nonce, o]) => [nonce, o.row.outcome, o.failedReads]), [['waiting', 'relay-queued-timeout', 2], ['sent', 'relay-queued-timeout', 0]], 'open notices');
console.log(JSON.stringify({ok: true}));
""")


CLIENTS = REPO / "dot_local/share/agent-harness/workflow_clients"
SCAN, SEND, WATCHDOG = CLIENTS / "watchdog-scan.ts", CLIENTS / "ask-owner.ts", REPO / "dot_t3/workflows/watchdog.ts"
FIRST_OUTAGE = "the first outage: one alert at the 12th failed read, no lost notice, and one row for each notice in each scan"
# (the rule that is broken, file, its text, the broken text, the test that must fail, the check that must fail in it). The text must be in the file exactly once.
BREAKS = [
    ("no second look before the row is written", SCAN, "if (!lookAtLog().open.has(nonce)) continue;", "",
     OverlappingScans.test_two_scans_at_once_settle_a_notice_once, "one row for each notice"),
    ("a notice is lost after 28 minutes", SCAN, "RELAY_REPLY_WAIT_MS = 30 * 60_000", "RELAY_REPLY_WAIT_MS = 28 * 60_000",
     LateReply.test_no_reply_is_a_failure_after_30_minutes_and_not_before, "still open at 29 minutes"),
    ("a notice is lost after 32 minutes", SCAN, "RELAY_REPLY_WAIT_MS = 30 * 60_000", "RELAY_REPLY_WAIT_MS = 32 * 60_000",
     LateReply.test_no_reply_is_a_failure_after_30_minutes_and_not_before, "failed at 31 minutes"),
    ("an error reply counts as sent", SCAN, 'state: problem ? "failed" : "relayed"', 'state: "relayed"',
     LateReply.test_an_error_reply_is_a_failure_at_once, "failed before the 30 minutes"),
    ("only the end of the log is read", SCAN, "readJsonlRows(LOG_PATH) : []", "readJsonlRows(LOG_PATH, 4 * 1024 * 1024) : []",
     LateReply.test_a_notice_is_settled_however_much_was_logged_after_it, "settled"),
    ("a row of the watchdog is a sign of life", SCAN, "!isByWatchdog(row) && ", "",
     LateReply.test_settling_a_notice_does_not_hide_a_missed_wake, "settled: the missed wake is reported"),
    ("any row with the nonce settles a notice", SCAN, "else if (!isByWatchdog(row)) continue;", "",
     Rules.test_which_notices_in_the_log_are_open, "open notices"),
    ("a failed read is a lost notice", SCAN, 'return { state: "read-error", detail', 'return { state: "failed", detail',
     FailedRead.test_a_failed_read_leaves_the_notice_open_and_a_later_read_clears_it, "its own outcome, although the 30 minutes are over"),
    ("the 13th failed read alerts, not the 12th", SCAN, "RELAY_READ_TRIES = 12", "RELAY_READ_TRIES = 13",
     FailedRead.test_reads_that_keep_failing_alert_once_in_each_outage, FIRST_OUTAGE),
    ("a fault that was reported is reported again", SCAN, " && !notices.some(([nonce]) => named.has(nonce))", "",
     FailedRead.test_reads_that_keep_failing_alert_once_in_each_outage, FIRST_OUTAGE),
    ("the report is not remembered", SCAN, "named.add(nonce)", "nonce",
     FailedRead.test_reads_that_keep_failing_alert_once_in_each_outage, FIRST_OUTAGE),
    ("a report about a settled notice still counts", SCAN, "!notices.some(([nonce]) => named.has(nonce))", "named.size === 0",
     OverlappingScans.test_a_report_that_lands_late_does_not_silence_the_next_outage, "the next outage is reported, once, with the first report before the settlement"),
    ("the scan row does not carry the report", WATCHDOG, "relayUnreadable: found.relayUnreadable,", "",
     FailedRead.test_reads_that_keep_failing_alert_once_in_each_outage, FIRST_OUTAGE),
    ("the scan row does not count the fault", WATCHDOG, "agentCheckErrors: found.agentCheckErrors,\n          workflowFailures: found.workflowFailures,\n          crashedRuns: found.crashedRuns,", "agentCheckErrors: found.agentCheckErrors,\n          workflowFailures: found.workflowFailures,\n          crashedRuns: 0,",
     FailedRead.test_reads_that_keep_failing_alert_once_in_each_outage, FIRST_OUTAGE),
    ("only the scan of the 12th failed read can report", SCAN, "o.failedReads >= RELAY_READ_TRIES", "o.failedReads === RELAY_READ_TRIES",
     FailedRead.test_a_stop_after_the_12th_failed_read_does_not_lose_the_alert, "the scan after the stop alerts, and the one after it does not"),
    ("a failed read is no longer logged after the 12th", SCAN, 'if (state === "open") continue;', 'if (state === "open" || (state === "read-error" && (lookAtLog().open.get(nonce)?.failedReads ?? 0) >= RELAY_READ_TRIES)) continue;',
     FailedRead.test_reads_that_keep_failing_alert_once_in_each_outage, FIRST_OUTAGE),
    ("a reply with another nonce counts", SEND, " AND json_extract(payload_json,'$.output.value.nonce') = ${sqlQuote(nonce)}", "",
     LateReply.test_no_reply_is_a_failure_after_30_minutes_and_not_before, "still open at 29 minutes"),
    ("a reply in another thread counts", SEND, "thread_id = ${sqlQuote(relayThreadId)} AND ", "",
     LateReply.test_no_reply_is_a_failure_after_30_minutes_and_not_before, "still open at 29 minutes"),
    ("a wait that ran out is read as an exit code", SEND, "if (res.timedOut) {\n", "if (false) {\n",
     EarlyRead.test_a_stored_relayed_reply_counts_as_sent, "one send and one read"),
    ("the reply found at the end of the wait is not used", SEND, "if (read.reply) return { ...answered(read.reply), early };", "",
     EarlyRead.test_a_stored_relayed_reply_counts_as_sent, "an ask: sent, and the card does not say NOT NOTIFIED"),
    ("the row does not say what the early read gave", SEND, "earlyRead: earlyReadResult(read)", 'earlyRead: "none"',
     EarlyRead.test_a_stored_relayed_reply_counts_as_sent, "an ask: the row says how"),
]


class BrokenOnPurpose(unittest.TestCase):
    """Each rule of the late notice is broken in turn, in memory, and the test that guards it must fail at the check that names the rule. No file is changed."""

    def test_each_broken_rule_fails_the_test_that_guards_it(self):
        for rule, file, text, wrong, guard, check in BREAKS:
            with self.subTest(rule):
                self.assertEqual(file.read_text().count(text), 1, f"the text of this rule moved: update BREAKS ({file.name})")
                broken = f"""{{
const fs = require('node:fs');
const readFile = fs.readFileSync;
process.on('exit', () => {{ fs.readFileSync = readFile; }});
fs.readFileSync = (file, ...rest) => file === {json.dumps(str(file))} ? readFile(file, 'utf8').replace({json.dumps(text)}, () => {json.dumps(wrong)}) : readFile(file, ...rest);
}}
"""
                case, method = guard.__qualname__.split(".")
                test = globals()[case](method)
                test.broken = broken
                with self.assertRaises(AssertionError) as failed:
                    test.debug()
                self.assertIn(f"Error: {check}: expected ", str(failed.exception))


if __name__ == "__main__":
    unittest.main()
