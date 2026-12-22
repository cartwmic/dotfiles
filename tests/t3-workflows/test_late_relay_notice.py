#!/usr/bin/env python3
"""A relay notice whose send did not end within the 180 s wait. ask-owner reads T3's stored reply once, right then (ask-owner.ts `storedRelayReply`).
A reply that comes later is settled by the watchdog's later check (watchdog-scan.ts `settleQueuedRelays`).

    python3 tests/t3-workflows/test_late_relay_notice.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness  # noqa: E402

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
// The healthy scratch database, with the relay thread's runs shown beside its own. Each run is [thread, output]; an output of undefined is a turn that ended with no reply.
const repliesDb = path.join(tmpRoot, 'replies.sqlite');
const relayRuns = (...runs) => {
  fs.copyFileSync(t3DbFile, repliesDb);
  execFileSync('sqlite3', ['-bail', repliesDb], {input: `ALTER TABLE orchestration_v2_projection_runs RENAME TO healthy_runs;
CREATE TABLE relay_runs(thread TEXT, payload TEXT);
CREATE VIEW orchestration_v2_projection_runs AS SELECT run_id, thread_id, status, completed_at, ordinal, requested_at, '{}' payload_json FROM healthy_runs
 UNION ALL SELECT 'relay-' || rowid, thread, 'completed', '2026-01-01T00:00:00.000Z', rowid, '2026-01-01T00:00:00.000Z', payload FROM relay_runs;
${runs.map(([thread, output]) => `INSERT INTO relay_runs VALUES (${sqlq(thread)}, ${sqlq(JSON.stringify({status: 'completed', output}))});`).join('\n')}`});
  process.env.WATCHDOG_T3_DB = repliesDb;
};
const RELAY = 'relay-thread';
const settling = () => logRows().filter(r => r.stage === 'ask-owner' && r.workflow === 'change' && r.outcome !== 'relay-queued-timeout');
const scan = async () => { await runAsync(WD, {}); return scans().pop(); };
"""


def scenario(name, body):
    run_harness(name, SETUP + body + WATCHDOG_END)


class LateReply(unittest.TestCase):
    def test_a_late_relayed_reply_clears_the_notice_once(self):
        scenario("late-relayed", r"""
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
        scenario("late-error", r"""
relayRuns([RELAY, reply({status: 'failed', error: 'Thread not found'})]);
writeJsonl(wfLog, [queued(NONCE, 4 * MIN, RUN_END)]);
const row = await scan();
same(settling().map(r => [r.outcome, r.nonce, r.runOutcome, r.detail]), [['notify-failed', NONCE, 'completed', 'relay reply: Thread not found']], 'failed before the 30 minutes');
same(row.notifyFailures, 1, 'counted by the same scan');
""")

    def test_no_reply_is_a_failure_after_30_minutes_and_not_before(self):
        scenario("late-none", r"""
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


EARLY = r"""
// `t3 thread send --wait` returns when the relay's turn ends, which can be long after its reply. This stand-in never returns, so the real runner kills it (after one second here, for the 180).
const bin = path.join(tmpRoot, 't3-waits');
fs.writeFileSync(bin, "#!/bin/sh\ntrap 'exit 130' TERM\ncat > /dev/null\nwhile :; do sleep 0.1; done\n", {mode: 0o755});
process.env.ASK_OWNER_T3_BIN = bin;
fs.writeFileSync(path.join(opsDir, 'coordinator-thread-id'), 'coord-thread');
fs.writeFileSync(path.join(opsDir, 'coordinator-relay-thread-id'), `${RELAY}\nenv-remote\n`);
const {makeAskOwner, endNoticeOnce} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const {runCommand} = globals.__loadHarnessFile('agent_check/intent-check.ts');
const ctx = {run: 'r1', threadId: 'coord-thread', threadSource: 'env'};
let nonce;
// Before each wait, `store(nonce)` puts in the database what T3 holds when the wait runs out.
const waitsWith = (store) => async (b, args, opts) => {
  if (args[0] !== 'thread') return runCommand(b, args, opts);
  nonce = /^NONCE: (.*)$/m.exec(opts.input)[1];
  store(nonce);
  return runCommand(b, args, {...opts, timeout: 1000});
};
const LATE = 'no relay reply within 180 s; the notice may still arrive';
const rows = () => logRows().filter(r => r.stage === 'ask-owner');
const ask = async (store) => {
  reset();
  seenSteps = new Set();
  const asker = makeAskOwner(T3, {Effect, Schema, runCommand: waitsWith(store)}, {workflow: 'change'});
  await runEffectSync(Effect.gen(function* () { return yield* asker.askOwner('approve-x', {title: 'Approve X?', choices: []}, ctx); }));
  return [rows().map(r => [r.outcome, r.notified ?? r.detail, r.route]).slice(0, -1), asks[0].opts.title.split('\n')[0]];
};
// Landing sends its end notice through this, and keeps the result in a record of its own.
const land = async (id, store) => {
  reset();
  const res = await endNoticeOnce(waitsWith(store), 'land', id, ctx, {outcome: 'landed'});
  return [res.ok, rows().map(r => r.outcome), logRows().find(r => r.outcome === 'notify-confirmed').state];
};
"""


class EarlyRead(unittest.TestCase):
    """The reply is already stored when the wait runs out, because the relay's turn is still running."""

    def test_a_stored_relayed_reply_counts_as_sent(self):
        scenario("early-relayed", EARLY + r"""
const store = (n) => relayRuns([RELAY, REAL], [RELAY, reply({nonce: n})]);
same(await ask(store), [[['ask-notified', true, 'relay']], 'Approve X?'], 'an ask: sent, and the card does not say NOT NOTIFIED');
same(await land('land-early-1', store), [true, ['run-end-notified'], 'notified'], 'landing: sent');
""")

    def test_a_stored_error_reply_fails_at_once(self):
        scenario("early-error", EARLY + r"""
const store = (n) => relayRuns([RELAY, reply({nonce: n, status: 'failed', error: 'Thread not found'})]);
same((await ask(store))[0], [['notify-failed', 'relay reply: Thread not found', 'relay'], ['ask-notified', false, 'relay']], 'an ask');
same(await land('land-early-2', store), [false, ['notify-failed'], 'send-not-ok'], 'landing');
""")

    def test_no_stored_reply_or_a_failed_read_stays_open_for_the_later_check(self):
        scenario("early-none", EARLY + r"""
const missing = path.join(tmpRoot, 'no-such.sqlite');
for (const [what, store] of [
  ['no reply', () => relayRuns([RELAY, undefined], [RELAY, REAL])],
  ['a failed read', () => { process.env.WATCHDOG_T3_DB = missing; }],
]) {
  same(await ask(store), [[['relay-queued-timeout', LATE, 'relay'], ['ask-notified', false, 'relay']], `NOT NOTIFIED: ${LATE}`], `${what}: an ask`);
  same([rows()[0].nonce, rows()[0].relayThreadId], [nonce, RELAY], `${what}: what the later check needs`);
  same(await land('land-' + what.replaceAll(' ', '-'), store), [false, ['relay-queued-timeout'], 'send-not-ok'], `${what}: landing`);
}
same(fs.existsSync(missing), false, 'the read does not create a database');
""")


class FailedRead(unittest.TestCase):
    def test_a_failed_read_leaves_the_notice_open_and_a_later_read_clears_it(self):
        scenario("late-read-error", r"""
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

    def test_a_read_that_never_works_is_reported_by_the_twelfth_failure(self):
        scenario("late-unreadable", r"""
process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'no-such.sqlite');
const failedRead = {...queued(NONCE, 0, RUN_END), outcome: 'relay-read-error'};
writeJsonl(wfLog, [queued(NONCE, 2 * HOUR, RUN_END), ...Array(10).fill(failedRead)]);
await scan();
same(settling().at(-1).outcome, 'relay-read-error', 'the 11th failure keeps it open');
const row = await scan();
same([settling().at(-1).outcome, settling().at(-1).detail.startsWith("the relay's reply could not be read in 12 tries: ")], ['notify-failed', true], 'the 12th reports it');
same(row.notifyFailures, 1, 'counted by the same scan');
await scan();
same(settling().length, 12, 'and nothing is read or written after that');
""")


class OverlappingScans(unittest.TestCase):
    def test_two_scans_at_once_settle_a_notice_once(self):
        """Both calls list the open notice before either has read the reply."""
        scenario("late-overlap", r"""
const {settleQueuedRelays} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
relayRuns([RELAY, REAL]);
writeJsonl(wfLog, [queued(NONCE, 4 * MIN, RUN_END), queued('n-lost', 31 * MIN, GATE)]);
await Promise.all([1, 2].map(() => settleQueuedRelays(Date.now(), repliesDb, 'sqlite3')));
same(settling().map(r => [r.nonce, r.outcome]).sort(), [[NONCE, 'run-end-notified'], ['n-lost', 'notify-failed']], 'one row for each notice');
""")


class Rules(unittest.TestCase):
    """The decisions on their own: no file, database or command."""

    def test_what_one_read_says_about_an_open_notice(self):
        run_harness("late-verdict", r"""
const {queuedRelayVerdict: verdict} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const MIN = 60_000;
const failed = (detail) => ({state: 'failed', detail});
const relayed = {state: 'relayed', detail: ''};
for (const [read, minutes, failedReads, expected, what] of [
  [{reply: {status: 'relayed', error: ''}}, 1, 0, relayed, 'relayed'],
  [{reply: {status: 'relayed', error: ''}}, 90, 11, relayed, 'relayed, however late and after failed reads'],
  [{reply: {status: 'failed', error: 'no'}}, 1, 0, failed('relay reply: no'), 'an error at once'],
  [{}, 29.9, 0, {state: 'open', detail: ''}, 'no reply yet'],
  [{}, 30, 0, failed('no relay reply within 30 minutes'), 'no reply in time'],
  [{readError: 'locked'}, 1, 0, {state: 'read-error', detail: "the relay's reply could not be read: locked"}, 'a failed read'],
  [{readError: 'locked'}, 900, 10, {state: 'read-error', detail: "the relay's reply could not be read: locked"}, 'a failed read long after the send'],
  [{readError: 'locked'}, 1, 11, failed("the relay's reply could not be read in 12 tries: locked"), 'the 12th failed read'],
]) same(verdict(read, minutes * MIN, failedReads), expected, what);
console.log(JSON.stringify({ok: true}));
""")

    def test_which_notices_in_the_log_are_open(self):
        run_harness("late-open", r"""
const {openQueuedRelays} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const row = (nonce, outcome, stage = 'ask-owner') => ({stage, outcome, nonce});
const open = openQueuedRelays([
  row('waiting', 'relay-queued-timeout'), row('waiting', 'relay-read-error'), row('waiting', 'relay-read-error'),
  row('lost', 'relay-queued-timeout'), row('lost', 'notify-failed'),
  row('ended', 'relay-queued-timeout'), row('ended', 'run-end-notified'),
  row('asked', 'relay-queued-timeout'), row('asked', 'relay-read-error'), row('asked', 'relay-confirmed'),
  row('other', 'relay-queued-timeout', 'end'), row(undefined, 'relay-queued-timeout'), row('cut', 'relay-read-error'),
]);
same([...open].map(([nonce, o]) => [nonce, o.row.outcome, o.failedReads]), [['waiting', 'relay-queued-timeout', 2]], 'open notices');
console.log(JSON.stringify({ok: true}));
""")


if __name__ == "__main__":
    unittest.main()
