"""Watchdog receipts for a Coordinator reached through a pod-local relay."""
import unittest

from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness


SETUP = WATCHDOG_SETUP + r"""
reset();
fs.mkdirSync(opsDir, {recursive:true});
const dest = 'mcp:coord-thread';
const other = 'mcp:other-thread';
process.env.AGENT_COORDINATOR_THREAD_ID = dest;
process.env.RELAY_FAIL = '0';
fs.writeFileSync(path.join(opsDir, 'coordinator-thread-id'), dest);
const relay = path.join(opsDir, 'coordinator-relay-thread-id');
const config = 'relay-thread\nenv-remote\n';
const state = path.join(opsDir, 'watchdog-alerted.json');
const receipts = () => JSON.parse(fs.readFileSync(state, 'utf8')).deliveries;
const events = () => wdRows().filter(r => r.action === 'watchdog-delivery');
const commands = path.join(tmpRoot, 'thread-commands');
const sentText = path.join(tmpRoot, 'sent-text');
// What the Coordinator's thread holds. Every other thread is empty.
const messages = path.join(tmpRoot, 'messages.json');
fs.writeFileSync(messages, '{"messages":[]}');
// The marker is random, so it is read from the text that was sent. The receipt and the log row must name that notice and its thread.
const sameNotice = (to = dest) => {
  const marker = /\[(wd-[^\]]+)\]\s*$/.exec(fs.readFileSync(sentText, 'utf8'))?.[1];
  if (!marker) fail('the sent text does not end with a marker');
  same(receipts().map(d => [d.marker, d.dest]), [[marker, to]], 'the receipt names the sent notice');
  same(events().map(r => [r.marker, r.destination]), [[marker, to]], 'the log row names the sent notice');
  return marker;
};
const {deliverNotice} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
process.env.WATCHDOG_T3_BIN = process.env.ASK_OWNER_T3_BIN = fakeBin('t3', `
[ "$1" = thread ] || exit 1
target=$3
[ "$3" = --messages ] && target="$3 $6"
echo "$2 $target" >> '${commands}'
case "$2 $3" in
  "show --messages") if [ "$6" = '${dest}' ]; then cat '${messages}'; else echo '{"messages":[]}'; fi ;;
  "send --wait")
    nonce=$(tee '${sentText}' | sed -n 's/^NONCE: //p')
    [ "$RELAY_FAIL" = 1 ] && exit 130
    printf '{"output":{"status":"relayed","error":"","nonce":"%s"}}' "$nonce" ;;
  "send ${dest}"|"send ${other}") cat > '${sentText}' ;;
  *) exit 1 ;;
esac`);
"""


def scenario(name, body):
    run_harness(name, SETUP + body + WATCHDOG_END)


class RelayTarget(unittest.TestCase):
    def test_only_the_relays_coordinator_matches(self):
        """The relay is passed in, so no setting is read from disk."""
        run_harness("relay-target", r"""
const {isRelayTarget} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const relayTo = coordinatorThreadId => ({relayThreadId: 'relay-thread', environmentId: 'env-remote', coordinatorThreadId});
const ids = ['mcp:coord-thread', 'coord-thread', 'other', '', 'mcp:'];
for (const [relay, expected, what] of [
  [relayTo('mcp:coord-thread'), [true, true, false, false, false], 'prefixed Coordinator'],
  [relayTo('coord-thread'), [true, true, false, false, false], 'bare Coordinator'],
  [relayTo('mcp:'), [false, false, false, false, false], 'an empty id never matches'],
  [null, [false, false, false, false, false], 'no relay'],
]) same(ids.map(id => isRelayTarget(id, relay)), expected, what);
console.log(JSON.stringify({ok: true}));
""")


class WatchdogRelayReadback(unittest.TestCase):
    def test_an_incomplete_relay_file_matches_nothing(self):
        scenario("relay-incomplete", r"""
const {isRelayTarget} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
same(isRelayTarget(dest), false, 'missing relay');
fs.writeFileSync(relay, 'relay-thread\n');
same(isRelayTarget(dest), false, 'missing environment');
fs.writeFileSync(relay, config);
same(isRelayTarget(dest), true, 'complete relay file');
""")

    def test_nonce_confirmed_relay_needs_no_local_receipt(self):
        scenario("relay-delivered", r"""
fs.writeFileSync(relay, config);
await deliverNotice('liveness', dest, 'still waiting');
same(calls(commands), ['send --wait'], 'one relay send and no local thread read');
same(receipts().map(d => [d.outcome, d.anchor, d.body]), [['sent', 'off', '']], 'settled receipt');
same(events().map(r => [r.outcome, r.route, r.anchor, r.notifyFailures]),
     [['sent', 'relay', 'off', 0]], 'delivery log');
sameNotice();
""")

    def test_relay_exit_130_keeps_the_card_failure_visible(self):
        scenario("relay-card-failed", r"""
fs.writeFileSync(relay, config);
process.env.RELAY_FAIL = '1';
fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  failed  change  change run\n');
await runAsync(WD, {});
same(calls(commands), ['send --wait'], 'no local read before or after exit 130');
same(receipts().map(d => [d.outcome, d.anchor, d.body]), [['not-sent', 'off', '']], 'failed receipt');
same(events().map(r => [r.outcome, r.route, r.anchor, r.notifyFailures, r.cardNoticeFailures]),
     [['not-sent', 'relay', 'off', 1, 1]], 'card failure log');
same(events()[0].detail.includes('relay t3 exit 130'), true, 'relay exit recorded');
sameNotice();
same(asks.map(a => a.opts.title.startsWith('NOT NOTIFIED: ')), [true], 'card warning');
""")

    def test_relay_disappears_before_the_direct_send(self):
        scenario("relay-disappears", r"""
// The writer unlinks the open pipe before the first read completes. The next read sees no relay.
execFileSync('mkfifo', [relay]);
const writer = require('node:child_process').spawn('sh', ['-c',
  'exec > "$1" && rm "$1" && printf "%s" "$2"', 'writer', relay, config]);
try {
  await deliverNotice('liveness', dest, 'still waiting');
} finally {
  writer.kill();
}
same(calls(commands), ['send ' + dest], 'direct send without a pre-send read');
same(receipts().map(d => [d.outcome, d.anchor]), [['pending', 'unknown']], 'missing direct boundary');
sameNotice();
""")

    def test_relay_appears_before_the_send(self):
        scenario("relay-appears", r"""
// The writer puts the complete file in place, then closes the open pipe empty. The first read sees no relay, and the next one does.
execFileSync('mkfifo', [relay]);
fs.writeFileSync(relay + '.new', config);
const writer = require('node:child_process').spawn('sh', ['-c',
  'exec > "$1" && mv -f "$1.new" "$1"', 'writer', relay]);
try {
  await deliverNotice('liveness', dest, 'still waiting');
} finally {
  writer.kill();
}
same(calls(commands), ['send --wait'], 'one relay send and no local thread read');
same(receipts().map(d => [d.outcome, d.anchor, d.body]), [['sent', 'off', '']], 'settled receipt');
sameNotice();
""")

    def test_legacy_pending_relay_is_superseded_without_retry(self):
        scenario("relay-legacy", r"""
fs.writeFileSync(relay, config);
const old = {kind:'liveness', marker:'old', dest, attempt:1, anchor:'unknown',
             outcome:'pending', sentAt:Date.now()-HOUR, body:'still waiting'};
// The kinds differ so that a row or receipt carrying the other notice's marker fails.
const recent = {...old, kind:'main-escalation', marker:'recent', sentAt:Date.now()};
const elsewhere = {...recent, kind:'open-items', marker:'elsewhere', dest:other};
fs.writeFileSync(state, JSON.stringify({deliveries:[old, recent, elsewhere]}));
const {result} = await runAsync(WD, {});
same(calls(commands), [], 'no thread read or retry');
same(receipts().map(d => [d.kind, d.marker, d.outcome, d.body]).sort(),
     [['liveness', 'old', 'superseded', ''], ['main-escalation', 'recent', 'superseded', ''],
      ['open-items', 'elsewhere', 'pending', 'still waiting']],
     'settle both before and after the retry deadline, and keep the notice to another thread');
const why = 'relay destination cannot be read back locally';
same(wdRows().filter(r => r.action === 'watchdog-readback').map(r => [r.kind, r.marker, r.outcome, r.detail]).sort(),
     [['liveness', 'old', 'superseded', why], ['main-escalation', 'recent', 'superseded', why]], 'one log row for each settled notice');
same(result.outcome, 'healthy', 'no false alert');
""")

    def test_direct_notice_is_still_confirmed_after_the_relay_appears(self):
        """A known anchor means the notice went direct, so it is read back even though its destination now has a relay."""
        scenario("relay-known-anchor", r"""
fs.writeFileSync(relay, config);
const before = {role:'user', runId:'run-before', text:'the message before the notice'};
fs.writeFileSync(messages, JSON.stringify({messages:[before, {role:'user', runId:'run-notice', text:'still waiting direct-1'}]}));
fs.writeFileSync(state, JSON.stringify({deliveries:[{kind:'liveness', marker:'direct-1', dest, attempt:1,
  anchor:'anchor', anchorRunId:before.runId, anchorSha:require('node:crypto').createHash('sha256').update(before.text).digest('hex'),
  outcome:'pending', sentAt:Date.now(), body:'still waiting'}]}));
await runAsync(WD, {});
same(receipts().map(d => [d.outcome, d.body]), [['confirmed', '']], 'direct notice confirmed');
same(calls(commands), ['show --messages ' + dest], 'one read of the saved thread and no send');
same(wdRows().filter(r => r.action === 'watchdog-readback').map(r => [r.outcome, r.marker, r.anchor]),
     [['confirmed', 'direct-1', 'anchor']], 'readback log');
""")

    def test_notice_to_another_thread_goes_direct_while_the_relay_is_configured(self):
        scenario("relay-other-thread", r"""
fs.writeFileSync(relay, config);
await deliverNotice('main-escalation', other, 'still waiting');
same(calls(commands), ['show --messages ' + other, 'send ' + other], 'read that thread before the direct send');
same(receipts().map(d => [d.outcome, d.anchor, d.body]),
     [['pending', 'empty', 'still waiting']], 'direct receipt retains retry text');
sameNotice(other);
""")

    def test_direct_send_into_an_empty_thread_is_confirmed_after_the_relay_appears(self):
        scenario("relay-absent", r"""
await deliverNotice('liveness', dest, 'still waiting');
same(calls(commands), ['show --messages ' + dest, 'send ' + dest], 'read the same thread before the direct send');
same(receipts().map(d => [d.outcome, d.anchor, d.body]),
     [['pending', 'empty', 'still waiting']], 'direct receipt retains retry text');
const marker = sameNotice();
fs.writeFileSync(relay, config);
fs.writeFileSync(messages, JSON.stringify({messages:[{role:'user', runId:'run-notice', text:fs.readFileSync(sentText, 'utf8')}]}));
fs.rmSync(commands);
await runAsync(WD, {});
same(receipts().map(d => [d.marker, d.outcome, d.body]), [[marker, 'confirmed', '']], 'confirmed after the relay appears');
same(calls(commands), ['show --messages ' + dest], 'one read of the same thread and no second send');
same(wdRows().filter(r => r.action === 'watchdog-readback').map(r => [r.outcome, r.marker, r.anchor]),
     [['confirmed', marker, 'empty']], 'readback log');
""")


QUEUED = r"""
const MIN = 60_000;
// A notice ask-owner stopped waiting for `ago` ms ago.
const queued = (nonce, ago, about) => ({utc: iso(ago - 3 * MIN), workflow: 'change', run: 'r1', stage: 'ask-owner', outcome: 'relay-queued-timeout',
  detail: 'no relay reply within 180 s; the notice may still arrive', nonce, sentAt: iso(ago), relayThreadId: 'relay-thread', route: 'relay', ...about});
const RUN_END = {runOutcome: 'completed'};
const GATE = {['ask']: 'approve-x'};
// The relay's replies belong to this test. A read-only view shows just the fields the later check reads; no T3 table is written. The scan's other database checks see empty views with the columns of the shared scratch database.
const replies = path.join(tmpRoot, 'replies.sqlite');
const emptyViews = execFileSync('sqlite3', [t3DbFile, `SELECT 'CREATE VIEW ' || m.name || ' AS SELECT ' || (SELECT group_concat('NULL ' || c.name) FROM pragma_table_info(m.name) c) || ' WHERE 0;'
  FROM sqlite_master m WHERE m.type = 'table' AND m.name <> 'orchestration_v2_projection_runs';`], {encoding: 'utf8'});
const answer = (nonce, status, error = '', thread = 'relay-thread') => ({thread, output: {status, error, nonce}});
const relayRuns = (...runs) => {
  fs.rmSync(replies, {force: true});
  execFileSync('sqlite3', ['-bail', replies], {input: `CREATE TABLE transcript(event TEXT);
CREATE VIEW orchestration_v2_projection_runs AS SELECT rowid run_id, event->>'$.thread' thread_id, 'completed' status, '2026-01-01T00:00:00.000Z' completed_at, rowid ordinal,
 '2026-01-01T00:00:00.000Z' requested_at, event payload_json FROM transcript;
${emptyViews}
${runs.map(r => `INSERT INTO transcript VALUES (${sqlq(JSON.stringify(r))});`).join('\n')}`});
  process.env.WATCHDOG_T3_DB = replies;
};
const settled = () => logRows().filter(r => r.stage === 'ask-owner' && r.workflow === 'change' && r.outcome !== 'relay-queued-timeout');
const scan = async () => { await runAsync(WD, {}); return scans().pop(); };
"""


def queued(name, body):
    scenario(name, QUEUED + body)


class QueuedRelay(unittest.TestCase):
    """The later check of a notice whose relay had not replied within the 180 s wait."""

    def test_a_late_relayed_reply_clears_it_once(self):
        queued("queued-relayed", r"""
relayRuns(answer('n-end', 'relayed'), answer('n-gate', 'relayed'));
writeJsonl(wfLog, [queued('n-end', 4 * MIN, RUN_END), queued('n-gate', 4 * MIN, GATE)]);
const first = await scan();
same(settled().map(r => [r.outcome, r.nonce, r.run, r.route, r.runOutcome, r['ask'], r.detail]),
     [['run-end-notified', 'n-end', 'r1', 'relay', 'completed', undefined, undefined], ['relay-confirmed', 'n-gate', 'r1', 'relay', undefined, 'approve-x', undefined]], 'both cleared');
same(settled().every(r => r.waitMs >= 4 * MIN && r.waitMs < 30 * MIN), true, 'the wait is measured from the send');
same([first.notifyFailures ?? 0, first.workflowFailures ?? 0], [0, 0], 'nothing counted as failed');
await scan();
same(settled().length, 2, 'settled once');
same(calls(commands), [], 'read-only: no message sent and no thread read');
""")

    def test_a_late_error_reply_is_a_failure_at_once(self):
        queued("queued-error", r"""
relayRuns(answer('n-end', 'failed', 'Thread not found'));
writeJsonl(wfLog, [queued('n-end', 4 * MIN, RUN_END)]);
const row = await scan();
same(settled().map(r => [r.outcome, r.nonce, r.runOutcome, r.detail]), [['notify-failed', 'n-end', 'completed', 'relay reply: Thread not found']], 'failed before the 30 minutes');
same(row.notifyFailures, 1, 'counted by the same scan');
""")

    def test_no_reply_is_a_failure_after_30_minutes_and_not_before(self):
        queued("queued-lost", r"""
// Replies that are not this notice's: another nonce, and the right nonce in another thread.
relayRuns(answer('n-other', 'relayed'), answer('n-gate', 'relayed', '', 'chat-live'));
writeJsonl(wfLog, [queued('n-gate', 29 * MIN, GATE)]);
await scan();
same(settled(), [], 'still open at 29 minutes');
writeJsonl(wfLog, [queued('n-gate', 31 * MIN, GATE)]);
const row = await scan();
same(settled().map(r => [r.outcome, r.nonce, r['ask'], r.detail]), [['notify-failed', 'n-gate', 'approve-x', 'no relay reply within 30 minutes']], 'failed at 31 minutes');
same(row.notifyFailures, 1, 'counted by the same scan');
await scan();
same(settled().length, 1, 'settled once');
""")

    def test_a_reply_that_cannot_be_read_waits_and_then_says_so(self):
        queued("queued-unreadable", r"""
process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'no-such.sqlite');
writeJsonl(wfLog, [queued('n-end', 5 * MIN, RUN_END)]);
await scan();
same(settled(), [], 'an unreadable database settles nothing early');
writeJsonl(wfLog, [queued('n-end', 31 * MIN, RUN_END)]);
await scan();
same(settled().map(r => [r.outcome, r.detail.startsWith("the relay's reply could not be read: ")]), [['notify-failed', true]], 'the row says why');
""")


if __name__ == "__main__":
    unittest.main()
