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
await deliverNotice('quiet', dest, 'still waiting');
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
await runWithMainFault();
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
  await deliverNotice('quiet', dest, 'still waiting');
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
  await deliverNotice('quiet', dest, 'still waiting');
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
const old = {kind:'quiet', marker:'old', dest, attempt:1, anchor:'unknown',
             outcome:'pending', sentAt:Date.now()-HOUR, body:'still waiting'};
// The kinds differ so that a row or receipt carrying the other notice's marker fails.
const recent = {...old, kind:'stuck-work', marker:'recent', sentAt:Date.now()};
const elsewhere = {...recent, kind:'open-items', marker:'elsewhere', dest:other};
fs.writeFileSync(state, JSON.stringify({deliveries:[old, recent, elsewhere]}));
const {result} = await runAsync(WD, {});
same(calls(commands), [], 'no thread read or retry');
same(receipts().map(d => [d.kind, d.marker, d.outcome, d.body]).sort(),
     [['open-items', 'elsewhere', 'pending', 'still waiting'], ['quiet', 'old', 'superseded', ''],
      ['stuck-work', 'recent', 'superseded', '']],
     'settle both before and after the retry deadline, and keep the notice to another thread');
const why = 'relay destination cannot be read back locally';
same(wdRows().filter(r => r.action === 'watchdog-readback').map(r => [r.kind, r.marker, r.outcome, r.detail]).sort(),
     [['quiet', 'old', 'superseded', why], ['stuck-work', 'recent', 'superseded', why]], 'one log row for each settled notice');
same(result.outcome, 'healthy', 'no false alert');
""")

    def test_direct_notice_is_still_confirmed_after_the_relay_appears(self):
        """A known anchor means the notice went direct, so it is read back even though its destination now has a relay."""
        scenario("relay-known-anchor", r"""
fs.writeFileSync(relay, config);
const before = {role:'user', runId:'run-before', text:'the message before the notice'};
fs.writeFileSync(messages, JSON.stringify({messages:[before, {role:'user', runId:'run-notice', text:'still waiting direct-1'}]}));
fs.writeFileSync(state, JSON.stringify({deliveries:[{kind:'quiet', marker:'direct-1', dest, attempt:1,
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
await deliverNotice('stuck-work', other, 'still waiting');
same(calls(commands), ['show --messages ' + other, 'send ' + other], 'read that thread before the direct send');
same(receipts().map(d => [d.outcome, d.anchor, d.body]),
     [['pending', 'empty', 'still waiting']], 'direct receipt retains retry text');
sameNotice(other);
""")

    def test_direct_send_into_an_empty_thread_is_confirmed_after_the_relay_appears(self):
        scenario("relay-absent", r"""
await deliverNotice('quiet', dest, 'still waiting');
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


class WatchdogDirectExit130(unittest.TestCase):
    def test_exit_130_on_a_direct_card_notice_is_settled_by_one_read_back(self):
        """t3 can deliver a notice and still exit 130. Only the named thread's own messages decide whether it arrived."""
        scenario("direct-exit-130", r"""
const sentTo = path.join(tmpRoot, 'landed.json');
process.env.LANDED = sentTo;
process.env.WATCHDOG_T3_BIN = process.env.ASK_OWNER_T3_BIN = fakeBin('t3-130', `
[ "$1" = thread ] || exit 1
target=$3
[ "$3" = --messages ] && target=$6
echo "$2 $target" >> '${commands}'
case "$2" in
  show) if [ "$target" = "$LANDED_IN" ] && [ -f "$LANDED" ]; then cat "$LANDED"; else cat '${messages}'; fi ;;
  send) tee '${sentText}' | python3 -c 'import json,sys
print(json.dumps({"messages":[{"role":"user","runId":"run-before","text":"earlier"},{"role":"user","runId":"run-notice","text":sys.stdin.read()}]}))' > "$LANDED"
    exit 130 ;;
esac`);
fs.writeFileSync(messages, JSON.stringify({messages:[{role:'user', runId:'run-before', text:'earlier'}]}));
for (const [what, landedIn, outcome, readback, failures] of [
  ['delivered', dest, 'confirmed', 'confirmed', 0],
  ['not delivered', '', 'not-sent', 'pending', 1],
  ['delivered to another thread', other, 'not-sent', 'pending', 1],
]) {
  for (const file of [state, commands, sentTo, wfLog]) fs.rmSync(file, {force: true});
  asks.length = 0;
  process.env.LANDED_IN = landedIn;
  await runWithMainFault();
  same(calls(commands).filter(c => c.startsWith('send ')), ['send ' + dest], what + ': sent once');
  sameNotice();
  same(receipts().map(d => [d.kind, d.outcome, d.anchor, d.exitCode, d.readback]), [['watchdog-alert', outcome, 'anchor', 130, readback]], what + ': receipt');
  same(events().map(r => [r.route, r.exitCode, r.readback, r.notifyFailures, r.cardNoticeFailures]), [['direct', 130, readback, failures, failures]], what + ': log row');
  same(asks.map(a => a.opts.title.startsWith('NOT NOTIFIED: ')), [failures === 1], what + ': card title');
}
""")


if __name__ == "__main__":
    unittest.main()
