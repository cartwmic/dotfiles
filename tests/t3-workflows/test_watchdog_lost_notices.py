"""What the watchdog does when its own message, or one of its own checks or sources, fails: it is told, and told once."""
import unittest

from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness


SETUP = WATCHDOG_SETUP + r"""
reset();
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
fs.mkdirSync(opsDir, {recursive:true});
setSendMode('ok');
// T3 answers, holds no runs, and shows a Coordinator thread that never holds the watchdog's message.
const T3_WORKS = `case "$1:$2" in
  thread:show) echo '{"thread":{"id":"coord-thread","status":"idle"},"messages":[{"id":"m0","role":"user","text":"hello"}]}' ;;
  workflow:*) : ;;
  *) echo '[]' ;;
esac`;
const t3 = (body = T3_WORKS) => { process.env.WATCHDOG_T3_BIN = fakeBin('t3-'+Math.random(), body); };
t3();
const ledger = (streams, asks = "echo '[]'") => { process.env.WATCHDOG_LEDGER_BIN = fakeBin('ledger-'+Math.random(), `case "$2" in
  workstreams) ${streams} ;;
  asks) ${asks} ;;
esac`); };
ledger("echo '[]'");
const stateFile = path.join(opsDir, 'watchdog-alerted.json');
// Every notice sent so far is now older than the 30 minutes the watchdog waits for it to show up.
const age = (minutes = 31) => {
  const state = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
  for (const d of state.deliveries) d.sentAt -= minutes * 60_000;
  fs.writeFileSync(stateFile, JSON.stringify(state));
};
// One scan: the titles of the cards it opened, and the messages the Coordinator's thread got.
const scan = async () => {
  const [cards, sent] = [asks.length, sends().length];
  await runAsync(WD, {});
  return {cards: asks.slice(cards).map(a => a.opts.title), messages: sends().slice(sent).filter(s => s.args[2] === 'coord-thread').map(s => s.stdin)};
};
// The state file as it is while the scan runs, after the read-back. `stopHalfway` puts it back, as if the last scan had stopped there.
const midScan = path.join(tmpRoot, 'mid-scan.json');
const watchMidScan = () => {
  process.env.WATCHDOG_T3_ENV_LIST_FILE = ''; // so the scan asks T3 for its links, which it does after the read-back
  t3(T3_WORKS.replace('  workflow:*)', `  environment:*) cp '${stateFile}' '${midScan}'; echo '[]' ;;\n  workflow:*)`));
};
const stopHalfway = () => fs.copyFileSync(midScan, stateFile);
// The same for a stop after the scan's last write and before anything it found was sent. Triage runs exactly there.
const beforeSend = path.join(tmpRoot, 'before-send.json');
process.env.WATCHDOG_TRIAGE_BIN = fakeBin('triage-'+Math.random(), `cp '${stateFile}' '${beforeSend}'; cat >/dev/null; cat '${verdictFile}'`);
const stopBeforeSend = () => { fs.copyFileSync(beforeSend, stateFile); fs.rmSync(beforeSend); };
const quiet = async (what, scans = 3) => {
  for (let i = 1; i <= scans; i++) same(await scan(), {cards:[], messages:[]}, `${what}: scan ${i} after it says nothing`);
};
const has = (what, text, ...parts) => { for (const part of parts) if (!String(text).includes(part)) fail(`${what}: no ${JSON.stringify(part)} in ${JSON.stringify(text)}`); };
const oneCard = (what, seen, ...parts) => { same(seen.cards.length, 1, `${what}: ${JSON.stringify(seen)}`); has(what, seen.cards[0], ...parts); };
const oneMessage = (what, seen, ...parts) => { same([seen.cards.length, seen.messages.length], [0, 1], `${what}: ${JSON.stringify(seen)}`); has(what, seen.messages[0], ...parts); };
// A thread that ended five hours ago and still owns an open ledger item.
const idleOwner = (...items) => {
  const db = path.join(tmpRoot, 'idle.sqlite');
  if (!fs.existsSync(db)) makeT3Db(db, {threads:[{id:'idle-owner', ago:300}]});
  process.env.WATCHDOG_T3_DB = db;
  ledger(`echo '${JSON.stringify(items.map(name => ({name, pane:'t3:idle-owner'})))}'`);
};
const failedRun = (id) => fs.appendFileSync(t3ListFile, `${id}  failed  change  change x\n`);
"""


def scenario(name, body):
    run_harness(name, SETUP + body + WATCHDOG_END)


# The log holds the rows caller_limits.py writes when it cannot read T3's record.
RECORD_UNREADABLE = r"""
oneMessage('the record', await scan(), "- new T3 threads are refused tools on ", "cannot read T3's record", 'guard.jsonl');
await quiet('the same episode', 2);
"""


class LostNotices(unittest.TestCase):
    def test_an_unsent_liveness_notice_opens_one_card(self):
        scenario("lost-liveness", r"""
idleOwner('parser-work');
setSendMode('fail');
oneCard('not sent', await scan(), 'the Coordinator was not told: ', 'parser-work stalled or is past its hold');
await quiet('sends still fail');
setSendMode('ok');
await quiet('sends work again');
idleOwner('parser-work', 'second-item');
oneMessage('a new flag, sent', await scan(), 'second-item');
setSendMode('fail');
idleOwner('parser-work', 'second-item', 'third-item');
oneCard('a new flag, not sent', await scan(), 'third-item stalled or is past its hold');
""")

    def test_an_unconfirmed_notice_is_sent_once_more_and_then_opens_one_card(self):
        scenario("lost-unconfirmed", r"""
failedRun('f0e1d2c3b4a5');
oneMessage('sent', await scan(), 'run change f0e1d2c3 is failed');
await quiet('inside the wait');
age();
const again = await scan();
oneMessage('not confirmed', again, 'run change f0e1d2c3 is failed', 'not confirmed, so this may have cleared since');
if (!/First sent \d{4}-\d\d-\d\dT[\d:.]+Z and not confirmed/.test(again.messages[0])) fail('the second message does not say when the first was sent: '+again.messages[0]);
await quiet('inside the second wait');
age();
oneCard('not confirmed twice', await scan(), 'the Coordinator was not told: ', 'run change f0e1d2c3 is failed');
age();
await quiet('after the card');
failedRun('aa11bb22cc33');
oneMessage('another run', await scan(), 'run change aa11bb22 is failed');
""")

    def test_an_unconfirmed_liveness_notice_opens_a_card_only_while_the_item_is_stalled(self):
        for name, still in (("standing", True), ("cleared", False)):
            with self.subTest(name):
                scenario("lost-liveness-" + name, r"""
idleOwner('parser-work');
oneMessage('sent', await scan(), 'parser-work');
age();
oneMessage('sent again', await scan(), 'parser-work');
if (!STILL) ledger("echo '[]'");
age();
const last = await scan();
if (STILL) oneCard('not confirmed twice', last, 'parser-work stalled or is past its hold');
else same(last, {cards:[], messages:[]}, 'the item is gone');
await quiet('after it');
""".replace("STILL", str(still).lower()))

    def test_a_notice_that_waited_for_days_is_still_sent_again(self):
        """The watchdog was down: the age of a notice about stopped work is no reason to drop it."""
        scenario("lost-old", r"""
failedRun('f0e1d2c3b4a5');
await scan();
age(3 * 24 * 60);
oneMessage('three days later', await scan(), 'run change f0e1d2c3 is failed', 'First sent ');
age(3 * 24 * 60);
oneCard('and again', await scan(), 'run change f0e1d2c3 is failed');
""")

    def test_a_direct_notice_is_not_dropped_when_the_coordinator_moves_behind_a_relay(self):
        for name, setup in (("stuck-work", "failedRun('f0e1d2c3b4a5')"), ("liveness", "idleOwner('parser-work')")):
            with self.subTest(name):
                scenario("lost-then-relay-" + name, r"""
SETUP;
t3('exit 2'); // no boundary can be read before the send
await scan();
const kind = 'KIND';
const kept = () => JSON.parse(fs.readFileSync(stateFile, 'utf8')).deliveries.filter(d => d.kind === kind).map(d => [d.attempt, d.route, d.anchor, d.outcome]);
same(kept(), [[1, 'direct', 'unknown', 'pending']], 'sent direct');
fs.writeFileSync(path.join(opsDir, 'coordinator-thread-id'), 'coord-thread\n');
fs.writeFileSync(path.join(opsDir, 'coordinator-relay-thread-id'), 'relay-thread\nenv-remote\n');
age();
await scan();
same(kept()[0], [1, 'direct', 'unknown', 'readback-failed'], 'the first send is not forgotten');
same(kept().length, 2, 'and is sent again');
""".replace("SETUP", setup).replace("KIND", name))

    def test_a_second_message_and_the_card_say_that_it_may_have_cleared(self):
        scenario("lost-partly-cleared", r"""
idleOwner('parser-work', 'second-item');
oneMessage('sent', await scan(), 'parser-work', 'second-item');
idleOwner('second-item');
age();
oneMessage('sent again', await scan(), 'may have cleared since', 'parser-work', 'second-item');
age();
oneCard('not confirmed twice', await scan(), 'sent and never seen, so it may have cleared since: ', 'parser-work', 'second-item');
""")

    def test_a_scan_that_stops_halfway_loses_no_notice(self):
        scenario("lost-halfway", r"""
failedRun('f0e1d2c3b4a5');
await scan();
watchMidScan();
age();
oneMessage('the repeat', await scan(), 'run change f0e1d2c3 is failed');
stopHalfway();
await quiet('a stop after the repeat', 1);
age();
oneCard('the repeat is not seen', await scan(), 'run change f0e1d2c3 is failed');
stopHalfway();
oneCard('a stop before the card', await scan(), 'run change f0e1d2c3 is failed');
await quiet('after the card');
""")

    def test_a_scan_that_stops_after_a_first_liveness_notice_tells_it_again_only_if_it_was_not_sent(self):
        for name, mode in (("sent", "ok"), ("not-sent", "fail")):
            with self.subTest(name):
                scenario("lost-first-liveness-" + name, r"""
idleOwner('thing-one');
watchMidScan();
setSendMode('MODE');
has('the first notice', (await scan()).messages.join(), 'thing-one');
setSendMode('ok');
stopHalfway();
if ('MODE' === 'ok') await quiet('a stop after the message was sent', 1);
else oneMessage('a stop after the failed send', await scan(), 'thing-one');
""".replace("MODE", mode))

    def test_a_stop_between_the_save_and_the_send_loses_nothing(self):
        """The scan has saved what it found, and the run ends before any message or card."""
        scenario("handoff-stuck", r"""
failedRun('f0e1d2c3b4a5');
oneMessage('the lines', await scan(), 'run change f0e1d2c3 is failed');
stopBeforeSend();
failedRun('aa11bb22cc33');
const both = await scan();
oneMessage('a stop before the message', both, 'run change f0e1d2c3 is failed', 'run change aa11bb22 is failed');
await quiet('after it');
""")
        scenario("handoff-card", r"""
failedRun('f0e1d2c3b4a5');
await scan();
age();
await scan();
age();
oneCard('not confirmed twice', await scan(), 'run change f0e1d2c3 is failed');
stopBeforeSend();
oneCard('a stop before the card', await scan(), 'the Coordinator was not told: ', 'run change f0e1d2c3 is failed');
await quiet('after the card');
""")
        scenario("handoff-unsent-liveness", r"""
idleOwner('parser-work');
setSendMode('fail');
oneCard('not sent', await scan(), 'parser-work stalled or is past its hold');
stopBeforeSend();
oneCard('a stop before the card', await scan(), 'parser-work stalled or is past its hold');
await quiet('after the card');
""")

    def test_a_stop_before_the_card_of_a_main_fault_opens_it_at_the_next_scan(self):
        scenario("handoff-main", r"""
const {scanCandidates, watchdogPaths, dropUntold, noteTold} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
await scanCandidates(Date.now(), watchdogPaths(), async () => [MAIN_FAULT]); // a scan that finds a fault on main, and no more: nothing was sent
oneCard('the next scan', await scan(), MAIN_FAULT);
await quiet('after the card');
// What was told goes, and only that.
const untold = {main:['m1','m2'], stuck:['s1','s2'], lostNotices:['l1']};
const saved = {untold: structuredClone(untold)};
dropUntold(saved, {});
same(saved.untold, untold, 'nothing told');
dropUntold(saved, {main:['m1','other'], stuck:['s1']});
same(saved.untold, {main:['m2'], stuck:['s2'], lostNotices:['l1']}, 'only the told lines go');
fs.writeFileSync(stateFile, JSON.stringify({...JSON.parse(fs.readFileSync(stateFile, 'utf8')), untold}));
noteTold({main:['m1'], stuck:['s1','s2'], lostNotices:[]});
same(JSON.parse(fs.readFileSync(stateFile, 'utf8')).untold, {main:['m2'], stuck:[], lostNotices:['l1']}, 'and in the file');
""")

    def test_a_scan_keeps_what_an_overlapping_scan_saved(self):
        """Both scans have read the state file. One saves what it found and stops, then the other saves, in either order."""
        overlap = r"""
const {scanCandidates, watchdogPaths, noteTold} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const save = (mainCheck) => scanCandidates(Date.now(), watchdogPaths(), mainCheck); // one scan up to its save: it reads the file, asks about main, and sends nothing
const overlap = (laterMain, meanwhile = () => {}) => save(async () => { await save(async () => laterMain); meanwhile(); return []; }); // the scan that started first saves last
const untold = () => JSON.parse(fs.readFileSync(stateFile, 'utf8')).untold;
"""
        with self.subTest("overlap-main"):
            scenario("overlap-main", overlap + r"""
const earlier = await overlap([MAIN_FAULT]);
same(earlier.mainAlerts, 0, 'the earlier scan did not find it');
oneCard('the next scan', await scan(), MAIN_FAULT);
await quiet('after the card');
""")
        with self.subTest("overlap-main-other-order"):
            scenario("overlap-main-other-order", overlap + r"""
let firstSaved, second;
const first = new Promise((done) => { firstSaved = done; });
await save(async () => { second = save(async () => { await first; return []; }); return [MAIN_FAULT]; });
same(untold().main, [MAIN_FAULT], 'the first scan saved it and stopped');
firstSaved();
same((await second).mainAlerts, 0, 'the second scan did not find it');
oneCard('the next scan', await scan(), MAIN_FAULT);
await quiet('after the card');
""")
        with self.subTest("overlap-notice"):
            scenario("overlap-notice", overlap + r"""
failedRun('f0e1d2c3b4a5');
await scan();
age();
await scan();
const earlier = await save(async () => { age(); await save(async () => []); return []; });
same([earlier.lostNotices.length, untold().lostNotices.length], [0, 1], 'only the later scan gave up on the notice');
oneCard('the next scan', await scan(), 'the Coordinator was not told: ', 'run change f0e1d2c3 is failed');
await quiet('after the card');
""")
        with self.subTest("overlap-told"):
            scenario("overlap-told", overlap + r"""
await overlap([MAIN_FAULT], () => noteTold({main:[MAIN_FAULT], stuck:[], lostNotices:[]}));
same(untold().main, [], 'what the later scan told does not come back');
await overlap([MAIN_FAULT]);
await overlap([]);
same(untold().main, [MAIN_FAULT], 'a line that both scans started with is there once');
""")

    def test_a_failure_is_known_by_what_it_is(self):
        scenario("failure-key", r"""
const {failureKey} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const lost = {workflow:'change', stage:'ask-owner', outcome:'notify-failed', run:'run-one', ask:'approve-plan', detail:'connection refused'};
const other = {workflow:'change', stage:'end', outcome:'turn-failed', run:'run-one', detail:'one'};
const clear = {workflow:'coordinator-clear', stage:'end', outcome:'coordinator-clear-stalled-failed', detail:'3 skips'};
for (const [what, row, change, alike] of [
  ['one question whose error text changes', lost, {detail:'timed out'}, true],
  ['two questions of one run', lost, {ask:'approve-merge'}, false],
  ['one question of two runs', lost, {run:'run-two'}, false],
  ['one failure of two runs', other, {run:'run-two'}, true],
  ['two failures of one run', other, {detail:'two'}, false],
  ['a stuck clear with another count', clear, {detail:'4 skips'}, true],
]) same(failureKey(row) === failureKey({...row, ...change}), alike, what);
""")

    def test_a_watchdog_that_may_not_run_still_follows_up_its_own_notice(self):
        scenario("lost-own-approval", r"""
const cfgApprovalsFile = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
failedRun('f0e1d2c3b4a5');
oneMessage('another notice, left alone from here on', await scan(), 'run change f0e1d2c3 is failed');
fs.writeFileSync(cfgApprovalsFile, fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/(  watchdog-hourly:\n(?:    .*\n)*?)    approved_by:.*\n/, '$1'));
oneMessage('sent', await scan(), 'approval incomplete: watchdog-hourly is enabled');
stopBeforeSend();
oneMessage('a stop before the message', await scan(), 'approval incomplete: watchdog-hourly is enabled');
await quiet('inside the wait');
age();
oneMessage('not confirmed', await scan(), 'approval incomplete: watchdog-hourly is enabled');
age();
oneCard('not confirmed twice', await scan(), 'approval incomplete: watchdog-hourly is enabled');
stopBeforeSend();
oneCard('a stop before the card', await scan(), 'approval incomplete: watchdog-hourly is enabled');
await quiet('after the card');
fs.copyFileSync(runtimeApprovalsPath, cfgApprovalsFile);
""")

    def test_two_waiting_runs_of_one_workflow_are_two_lost_notices(self):
        scenario("lost-two-runs", r"""
const row = (run, detail) => ({utc:iso(1000), workflow:'change', run, stage:'ask-owner', outcome:'notify-failed', ask:'approve-plan', detail});
writeJsonl(wfLog, [row('run-one', 'connection refused')]);
oneMessage('the first', await scan(), 'change run run-one, question approve-plan');
fs.appendFileSync(wfLog, JSON.stringify(row('run-one', 'timed out')) + '\n');
await quiet('the same run with another error text', 1);
fs.appendFileSync(wfLog, JSON.stringify(row('run-two', 'connection refused')) + '\n');
oneMessage('the second', await scan(), 'change run run-two');
""")

    def test_a_retry_that_cannot_be_sent_opens_the_card_at_once(self):
        scenario("lost-retry", r"""
failedRun('f0e1d2c3b4a5');
await scan();
age();
setSendMode('fail');
oneCard('the retry was not sent', await scan(), 'run change f0e1d2c3 is failed');
age();
await quiet('after the card');
""")

    def test_an_unconfirmed_card_notice_opens_nothing(self):
        """A card about a card would loop."""
        scenario("lost-card-notice", r"""
await runWithMainFault();
age();
await quiet('the card notice was not confirmed');
""")

    def test_a_card_names_the_main_fault_first_and_the_unsent_lines_after(self):
        scenario("lost-with-main", r"""
setSendMode('fail');
await runWithMainFault({stuck:['stalled thread one']});
const {title} = asks.at(-1).opts;
has('card', title, MAIN_FAULT, 'the Coordinator was not told: stalled thread one');
same(title.indexOf(MAIN_FAULT) < title.indexOf('stalled thread one'), true, 'the main fault comes first');
await runWithMainFault({mainAlerts:3, details:[1,2,3].map(n => `dotfiles: merge ${String(n).repeat(40)} has no review record`).join('\n'), stuck:['stalled thread two']});
const long = asks.at(-1).opts.title;
has('three merges', long, 'dotfiles: merge 1111', 'the Coordinator was not told: stalled thread two');
same(long.length <= 280, true, 'it fits the card');
""")

    def test_a_card_title_keeps_whole_lines_and_counts_the_rest(self):
        run_harness("first-lines", r"""
runScenario(async () => {
  const {firstLines, stuckNotice} = watchdogMod;
  same(stuckNotice(['one', 'two']).split('\n').slice(1), ['- one', '- two'], 'the message has a line for each stuck thing');
  for (const [lines, want] of [
    [['one', 'two'], 'one; two'],
    [['a'.repeat(100), 'b'.repeat(100), 'c'], 'a'.repeat(100) + '; and 2 more'],
    [['a'.repeat(200)], 'a'.repeat(160)],
    [['a'.repeat(200), 'b'], 'a'.repeat(160) + '; and 1 more'],
  ]) same(firstLines(lines), want, lines.map(l => l.length).join('+'));
  console.log(JSON.stringify({ok:true}));
});
""")


class BrokenWatchdog(unittest.TestCase):
    def test_a_broken_check_is_told_once_until_it_works_again(self):
        scenario("broken-check", r"""
await quiet('all checks work', 1);
for (const round of ['first failure', 'failure after a good read']) {
  process.env.WATCHDOG_T3_LIST_FILE = path.join(tmpRoot, 'absent-list');
  oneMessage(round, await scan(), 'a watchdog check does not work: `t3 workflow list` failed');
  await quiet(round);
  process.env.WATCHDOG_T3_LIST_FILE = t3ListFile;
  await quiet('the check works again', 1);
}
""")

    def test_a_source_that_cannot_be_read_is_told_once_until_it_can(self):
        scenario("broken-source", r"""
for (const round of ['first failure', 'failure after a good read']) {
  ledger('exit 1');
  oneMessage(round, await scan(), 'the watchdog cannot read a source, so stuck work there is not seen: ledger');
  await quiet(round);
  ledger("echo '[]'");
  await quiet('the source is back', 1);
}
""")

    def test_many_unreadable_threads_are_one_line_and_a_skipped_one_is_not_told_again(self):
        scenario("broken-threads", r"""
process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'absent.sqlite'); // no database: each thread is read with `thread show`
process.env.STEWARD_WATCHDOG_THREADS = '0'; // the stall check reads only the database
const unreadable = (test) => t3(`[ "$1:$2" = thread:show ] && { ${test}; } && exit 2; ` + T3_WORKS);
const own = (...items) => ledger(`echo '${JSON.stringify(items.map(([name, ...threads]) => ({name, pane:'t3:'+threads[0], conversation:threads[1] ?? threads[0]})))}'`);
unreadable('true');
own(...[1,2,3,4,5,6,7].map(n => ['item-'+n, 'owner-'+n]));
const seven = await scan();
oneMessage('seven threads', seven, 'the watchdog cannot read 7 owner threads', ...[1,2,3,4,5,6,7].map(n => `item-${n} (thread owner-${n}):`));
await quiet('the same seven');
own(['item-1', 'owner-1']);
await quiet('the other items are gone');
// Its second thread is live, so the scan never gets to the unreadable one: nothing was learned about it.
t3(`case "$*" in *owner-live*) echo '{"thread":{"id":"owner-live","activeRunId":"r"}}'; exit 0 ;; *owner-1*) exit 2 ;; esac; ` + T3_WORKS);
own(['item-1', 'owner-live', 'owner-1']);
await quiet('the unreadable thread was not tried', 2);
own(['item-1', 'owner-1']);
await quiet('and is still unreadable');
own(['item-2', 'owner-1']);
oneMessage('the same thread for another item', await scan(), 'the watchdog cannot read 1 owner thread,', 'item-2 (thread owner-1):');
own();
await quiet('the item is gone', 1);
own(['item-2', 'owner-1']);
oneMessage('the item is back', await scan(), 'item-2 (thread owner-1):');
t3(`[ "$1:$2" = thread:show ] && { echo '{"thread":{"id":"owner-1","activeRunId":"r"}}'; exit 0; }; ` + T3_WORKS);
await quiet('the thread is read', 1);
unreadable('true');
oneMessage('and fails again', await scan(), 'item-2 (thread owner-1):');
""")

    def test_a_t3_record_that_cannot_be_read_is_told_once(self):
        for rows in (1, 20):
            with self.subTest(rows=rows):
                scenario("record-unreadable-%d" % rows, r"""
const row = (ago) => ({utc:iso(ago), workflow:'caller-limits', action:'read-t3-record', outcome:'record-read-failed', detail:'x'});
writeJsonl(wfLog, Array.from({length:%d}, (_, i) => row(20_000 + i * 1000)));
""" % rows + RECORD_UNREADABLE + r"""
fs.appendFileSync(wfLog, JSON.stringify(row(10_000)) + '\n');
await quiet('another refused call', 1);
""")

    def test_a_scheduled_clear_that_keeps_being_skipped_is_told_again_after_twelve_hours(self):
        scenario("clear-stalled", r"""
const row = (ago, skips) => ({utc:iso(ago), workflow:'coordinator-clear', run:'r'+skips, outcome:'coordinator-clear-stalled-failed', consecutiveSkips:skips, reason:'busy', detail:`${skips} consecutive coordinator-clear skips without a clear (last reason: busy)`});
writeJsonl(wfLog, [row(5000, 3)]);
oneMessage('three skips', await scan(), "the Coordinator's scheduled clear is stuck: 3 skips in a row (last reason: busy)");
await quiet('the same row');
fs.appendFileSync(wfLog, JSON.stringify(row(3000, 4)) + '\n');
await quiet('the next skip', 1);
fs.appendFileSync(wfLog, JSON.stringify({utc:iso(1000), workflow:'change', run:'r9', stage:'build', outcome:'turn-failed'}) + '\n');
await quiet('any other failed row stays in the log', 1);
const state = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
for (const key of Object.keys(state.failures)) state.failures[key] = String(Number(state.failures[key]) - 12 * 3_600_000);
fs.writeFileSync(stateFile, JSON.stringify(state));
fs.appendFileSync(wfLog, JSON.stringify(row(500, 5)) + '\n');
oneMessage('the skip twelve hours later', await scan(), '5 skips in a row');
""")


class MergeGap(unittest.TestCase):
    """Three or more pull requests are open, and nothing has merged for three hours."""

    SETUP = r"""
process.env.STEWARD_HOSTNAME = 'omarchy';
const home = require('node:os').homedir();
if (!home.startsWith(tmpRoot)) fail('the test would use the real home');
const binHome = path.join(home, '.local/bin');
fs.mkdirSync(binHome, {recursive:true});
process.env.PATH = binHome + path.delimiter + process.env.PATH; // before the harness's own gh
const HOURS = 3_600_000;
const ago = (hours) => new Date(Date.now() - hours * HOURS).toISOString();
// GitHub as the check asks it: the counts, then the last test run.
const github = (open, lastMerge, testRun = ago(1)) => fs.writeFileSync(path.join(binHome, 'gh'), `#!/bin/sh
case "$2" in
  graphql) echo '${JSON.stringify({open, lastMerge})}' ;;
  *) echo '${testRun}' ;;
esac
`, {mode: 0o755});
const triaged = path.join(tmpRoot, 'triaged');
process.env.WATCHDOG_TRIAGE_BIN = fakeBin('triage', `touch '${triaged}'; cat >/dev/null; cat '${verdictFile}'`);
const actionLog = path.join(tmpState, 'coordinator/actions.jsonl');
fs.mkdirSync(path.dirname(actionLog), {recursive:true});
const action = (action, repo, ts) => fs.appendFileSync(actionLog, JSON.stringify({ts, action, repo}) + '\n');
action('land', 'cartwmic/dotfiles', ago(5));
const noModel = () => { if (fs.existsSync(triaged)) fail('a model was asked about a gap between merges'); };
const GAP = 'nothing has merged in dotfiles since ';
"""

    def gap(self, name, body):
        scenario(name, self.SETUP + body)

    def test_a_gap_is_told_once_and_again_only_after_a_merge(self):
        self.gap("merge-gap", r"""
github(3, ago(2.9));
await quiet('less than three hours', 1);
github(2, ago(3.1));
await quiet('two pull requests', 1);
const last = ago(3.1), tried = ago(0.5);
action('review', 'cartwmic/dotfiles', tried);
action('review', 'cartwmic/other', ago(0.1));
github(4, last);
const minute = (iso) => iso.slice(0, 16).replace('T', ' ') + ' UTC';
oneMessage('the gap', await scan(), GAP + minute(last) + ' (3.1 hours)', 'and 4 pull requests are open', 'attempt was at ' + minute(tried));
await quiet('the same gap');
github(9, last);
await quiet('more pull requests in the same gap', 1);
github(9, ago(1));
await quiet('a merge', 1);
github(9, ago(3.05));
oneMessage('the next gap', await scan(), GAP, 'and 9 pull requests');
noModel();
""")

    def test_the_two_settings_and_the_line(self):
        self.gap("merge-gap-rule", r"""
const {mergeGapDue, mergeGapLine} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-12-22T12:00:00Z');
const due = (open, lastMerge, told) => mergeGapDue({open, lastMerge}, at, told);
same([due(3, '2026-12-22T09:00:00Z'), due(3, '2026-12-22T09:00:01Z'), due(2, '2026-12-22T09:00:00Z')], [true, false, false], 'three hours and three pull requests');
same([due(3, '2026-12-22T09:00:00Z', '2026-12-22T09:00:00Z'), due(3, '2026-12-22T09:00:00Z', '2026-12-22T08:00:00Z')], [false, true], 'told, and told before a later merge');
has('the line', mergeGapLine({open: 5, lastMerge: '2026-12-22T08:30:00Z'}, at, '2026-12-22T11:15:00Z'),
  GAP + '2026-12-22 08:30 UTC (3.5 hours)', 'and 5 pull requests are open', 'attempt was at 2026-12-22 11:15 UTC');
""")

    def test_a_gap_is_one_more_line_in_the_stuck_work_message(self):
        self.gap("merge-gap-joined", r"""
github(3, ago(4));
failedRun('f0e1d2c3b4a5');
oneMessage('both', await scan(), 'run change f0e1d2c3 is failed', GAP);
age();
const again = await scan();
oneMessage('the stuck run is not confirmed', again, 'run change f0e1d2c3 is failed');
if (again.messages[0].includes(GAP)) fail('the gap was told twice');
""")

    def test_a_gap_never_reaches_the_owner(self):
        self.gap("merge-gap-unsent", r"""
github(3, ago(4));
setSendMode('fail');
same((await scan()).cards, [], 'not sent');
setSendMode('ok');
oneMessage('sent at the next scan', await scan(), GAP);
age();
await quiet('not confirmed after 30 minutes');
noModel();
""")

    def test_github_that_cannot_be_read_is_a_log_row(self):
        self.gap("merge-gap-unreadable", r"""
fs.writeFileSync(path.join(binHome, 'gh'), '#!/bin/sh\necho "HTTP 502" >&2; exit 1\n', {mode: 0o755});
await quiet('GitHub is down', 1);
const rows = fs.readFileSync(wfLog, 'utf8').split('\n').filter(l => l.includes('"merge-gap"')).map(l => JSON.parse(l));
same(rows.map(r => [r.outcome, r.detail]), [['unavailable', 'HTTP 502']], 'the row');
github(3, ago(4));
oneMessage('GitHub is back', await scan(), GAP);
""")


class MainFaultCard(unittest.TestCase):
    def test_the_card_offers_its_three_choices(self):
        scenario("main-fault-card", r"""
await runWithMainFault();
const {choices} = asks[0].opts;
same(choices.map(c => c.value), ['ack', 'investigate', 'disable-all'], 'choices');
same(choices.filter(c => c.requireReason === true).map(c => c.value), ['investigate'], 'investigate needs a reason');
""")


if __name__ == "__main__":
    unittest.main()
