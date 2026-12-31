"""Watchdog messages to a Coordinator reached through a pod-local relay."""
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
const untold = () => JSON.parse(fs.readFileSync(path.join(opsDir, 'watchdog-alerted.json'), 'utf8')).untold;
const events = () => wdRows().filter(r => r.action === 'watchdog-delivery');
const commands = path.join(tmpRoot, 'thread-commands');
const sentText = path.join(tmpRoot, 'sent-text');
// The marker is random, so it is read from the text that was sent.
const sentMarker = () => /\[(wd-[^\]]+)\]\s*Job: .*\nSeat: .*$/.exec(fs.readFileSync(sentText, 'utf8'))?.[1] ?? fail('the sent text does not end with a marker');
const {deliverNotice} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
process.env.WATCHDOG_T3_BIN = process.env.ASK_OWNER_T3_BIN = fakeBin('t3', `
[ "$1" = thread ] || exit 1
echo "$2 $3" >> '${commands}'
case "$2 $3" in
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


class WatchdogRelay(unittest.TestCase):
    def test_an_incomplete_relay_file_matches_nothing(self):
        scenario("relay-incomplete", r"""
const {isRelayTarget} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
same(isRelayTarget(dest), false, 'missing relay');
fs.writeFileSync(relay, 'relay-thread\n');
same(isRelayTarget(dest), false, 'missing environment');
fs.writeFileSync(relay, config);
same(isRelayTarget(dest), true, 'complete relay file');
""")

    def test_a_relayed_message_is_told_and_logged(self):
        scenario("relay-delivered", r"""
fs.writeFileSync(relay, config);
same((await deliverNotice('no-alarm', dest, 'still waiting')).ok, true, 'relayed');
same(calls(commands), ['send --wait'], 'one relay send');
same(events().map(r => [r.outcome, r.route, r.state, r.notifyFailures, r.marker, r.destination]), [['sent', 'relay', 'delivered', 0, sentMarker(), dest]], 'delivery log');
""")

    def test_a_relay_that_gives_no_answer_is_not_success(self):
        scenario("relay-no-answer", r"""
process.env.STEWARD_HOSTNAME = 'omarchy'; // relay without a desktop collecting its reports
fs.writeFileSync(relay, config);
fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  failed  change  change x\n');
process.env.RELAY_FAIL = '1';
same((await runAsync(WD, {})).result.outcome, 'notice-unsent', 'exit 130');
const line = 'run change f0e1d2c3 is failed';
same(untold(), {main:[], stuck:[line], marker:sentMarker()}, 'the line is kept with its marker');
same(events().map(r => [r.outcome, r.route, r.state, r.notifyFailures]), [['not-sent', 'relay', 'unknown', 1]], 'delivery log');
if (!events()[0].detail.includes('relay t3 exit 130')) fail('the relay exit is not on the row: '+events()[0].detail);
const marker = sentMarker();
process.env.RELAY_FAIL = '0';
same((await runAsync(WD, {})).result.outcome, 'told', 'the next scan');
same([sentMarker(), untold().stuck, asks.length], [marker, [], 0], 'the same message under the same marker, and no card');
""")

    def test_only_the_desktop_retries_a_saved_watchdog_report(self):
        scenario("saved-relay", r"""
process.env.STEWARD_HOSTNAME = 'agent-host';
fs.writeFileSync(relay, config);
fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  failed  change  change x\n');
process.env.RELAY_FAIL = '1';
same((await runAsync(WD, {})).result.outcome, 'notice-unsent', 'exit 130');
const pending = path.join(opsDir,'relay-reports',events()[0].recovery+'.json');
const saved = JSON.parse(fs.readFileSync(pending, 'utf8'));
if (!saved.message.includes('run change f0e1d2c3 is failed') || !saved.message.includes(sentMarker())) fail('lost notice or marker');
await runAsync(WD, {});
same(calls(commands), ['send --wait'], 'no competing send on the broken relay');
""")

    def test_notice_to_another_thread_goes_direct_while_the_relay_is_configured(self):
        scenario("relay-other-thread", r"""
fs.writeFileSync(relay, config);
await deliverNotice('open-items', other, 'still waiting');
same(calls(commands), ['send ' + other], 'one direct send');
same(events().map(r => [r.outcome, r.route, r.marker, r.destination]), [['sent', 'direct', sentMarker(), other]], 'delivery log');
""")


if __name__ == "__main__":
    unittest.main()
