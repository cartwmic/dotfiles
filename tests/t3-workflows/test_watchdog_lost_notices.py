"""What the watchdog does when its own message, or one of its own checks or sources, fails: it is told, and told once."""
import unittest

from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness


SETUP = WATCHDOG_SETUP + r"""
reset();
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
fs.mkdirSync(opsDir, {recursive:true});
setSendMode('ok');
// T3 answers and holds no runs.
const T3_WORKS = `case "$1:$2" in
  workflow:*) : ;;
  *) echo '[]' ;;
esac`;
const t3 = (body = T3_WORKS) => { process.env.WATCHDOG_T3_BIN = fakeBin('t3-'+Math.random(), body); };
t3();
const stateFile = path.join(opsDir, 'watchdog-alerted.json');
const untold = () => JSON.parse(fs.readFileSync(stateFile, 'utf8')).untold;
// One scan: the titles of the cards it opened, and the messages it sent to the Coordinator's thread, those that failed too.
const scan = async () => {
  const [cards, sent] = [asks.length, sends().length];
  await runAsync(WD, {});
  return {cards: asks.slice(cards).map(a => a.opts.title), messages: sends().slice(sent).filter(s => s.args[2] === 'coord-thread').map(s => s.stdin)};
};
// The state file as it is on disk while a message is being sent. `stopBeforeSend` puts it back, as if that run had stopped there. T3's record holds no such message.
const beforeSend = path.join(tmpRoot, 'before-send.json');
process.env.ASK_OWNER_T3_BIN = fakeBin('t3-send', `cp '${stateFile}' '${beforeSend}'; exec '${t3Path}' "$@"`);
const stopBeforeSend = () => { fs.copyFileSync(beforeSend, stateFile); fs.rmSync(beforeSend); };
const quiet = async (what, scans = 3) => {
  for (let i = 1; i <= scans; i++) same(await scan(), {cards:[], messages:[]}, `${what}: scan ${i} after it says nothing`);
};
const has = (what, text, ...parts) => { for (const part of parts) if (!String(text).includes(part)) fail(`${what}: no ${JSON.stringify(part)} in ${JSON.stringify(text)}`); };
const oneMessage = (what, seen, ...parts) => { same([seen.cards.length, seen.messages.length], [0, 1], `${what}: ${JSON.stringify(seen)}`); has(what, seen.messages[0], ...parts); };
const MAIN_FAULT = 'dotfiles: RED  1 unhandled red(s) on main';
const failedRun = (id) => fs.appendFileSync(t3ListFile, `${id}  failed  change  change x\n`);
"""


def scenario(name, body):
    run_harness(name, SETUP + body + WATCHDOG_END)


# The log holds the rows caller_limits.py writes when it cannot read T3's record.
RECORD_UNREADABLE = r"""
oneMessage('the record', await scan(), "Watchdog: new T3 threads are refused tools on ", "cannot read T3's record", 'guard.jsonl');
await quiet('the same episode', 2);
"""


class LostNotices(unittest.TestCase):
    def test_a_report_saved_for_desktop_recovery_does_not_alert_through_the_broken_relay(self):
        scenario("lost-relay", r"""
const row = {utc:iso(1000), workflow:'steward-board-grooming', stage:'ask-owner', outcome:'notify-failed',
  run:'board', route:'relay', detail:'record-unreadable'};
writeJsonl(wfLog, [{...row,recovery:'saved'}]);
await quiet('desktop checks the saved report', 1);
writeJsonl(wfLog, [row]);
oneMessage('no saved copy', await scan(), 'steward-board-grooming run board');
""")


    def test_an_unsent_message_is_sent_at_the_next_scan_with_what_is_new(self):
        scenario("lost-unsent", r"""
failedRun('f0e1d2c3b4a5');
setSendMode('fail');
for (const at of ['first', 'second']) {
  oneMessage(`${at} try`, await scan(), 'run change f0e1d2c3 is failed');
  same([wdRows().at(-1).outcome, untold().stuck], ['notice-unsent', ['run change f0e1d2c3 is failed']], `${at} try: not told, and it says so`);
}
failedRun('aa11bb22cc33');
setSendMode('ok');
oneMessage('sends work again', await scan(), 'run change f0e1d2c3 is failed', 'run change aa11bb22 is failed');
same([wdRows().at(-1).outcome, untold()], ['told', {main:[], stuck:[], marker:''}], 'told');
await quiet('after it');
""")

    def test_a_stop_between_the_save_and_the_send_loses_nothing(self):
        """The scan has saved what it found, and the run ends before its message goes out."""
        scenario("handoff-stuck", r"""
failedRun('f0e1d2c3b4a5');
oneMessage('the lines', await scan(), 'run change f0e1d2c3 is failed');
stopBeforeSend();
failedRun('aa11bb22cc33');
const both = await scan();
oneMessage('a stop before the message', both, 'run change f0e1d2c3 is failed', 'run change aa11bb22 is failed');
await quiet('after it');
""")

    def test_a_stop_before_a_main_fault_is_told_tells_it_at_the_next_scan(self):
        scenario("handoff-main", r"""
const {scanCandidates, watchdogPaths, markTold} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
await scanCandidates(Date.now(), watchdogPaths(), async () => [MAIN_FAULT]); // a scan that finds a fault on main, and no more: nothing was sent
oneMessage('the next scan', await scan(), MAIN_FAULT);
await quiet('after it');
// What was told goes, and only that.
const saved = {untold: {main:['m1','m2'], stuck:['s1','s2'], marker:'one'}};
markTold(saved, {main:['m1','other'], stuck:['s1']});
same(saved.untold, {main:['m2'], stuck:['s2'], marker:''}, 'only the told lines go, and the rest gets a new marker');
""")

    def test_a_scan_keeps_what_an_overlapping_scan_saved(self):
        """Both scans have read the state file. One saves what it found and stops, then the other saves, in either order."""
        overlap = r"""
const {scanCandidates, watchdogPaths, tellCoordinator} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const save = (mainCheck) => scanCandidates(Date.now(), watchdogPaths(), mainCheck); // one scan up to its save: it reads the file, asks about main, and sends nothing
const overlap = (laterMain, meanwhile = () => {}) => save(async () => { await save(async () => laterMain); await meanwhile(); return []; }); // the scan that started first saves last
"""
        with self.subTest("overlap-main"):
            scenario("overlap-main", overlap + r"""
const earlier = await overlap([MAIN_FAULT]);
same(earlier.main, [], 'the earlier scan did not find it');
oneMessage('the next scan', await scan(), MAIN_FAULT);
await quiet('after it');
""")
        with self.subTest("overlap-main-other-order"):
            scenario("overlap-main-other-order", overlap + r"""
let firstSaved, second;
const first = new Promise((done) => { firstSaved = done; });
await save(async () => { second = save(async () => { await first; return []; }); return [MAIN_FAULT]; });
same(untold().main, [MAIN_FAULT], 'the first scan saved it and stopped');
firstSaved();
same((await second).main, [], 'the second scan did not find it');
oneMessage('the next scan', await scan(), MAIN_FAULT);
await quiet('after it');
""")
        with self.subTest("overlap-told"):
            scenario("overlap-told", overlap + r"""
await overlap([MAIN_FAULT], () => tellCoordinator([MAIN_FAULT], []));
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

    def test_a_watchdog_that_may_not_run_still_sends_its_own_notice_again(self):
        scenario("lost-own-approval", r"""
const cfgApprovalsFile = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
failedRun('f0e1d2c3b4a5');
oneMessage('another notice, left alone from here on', await scan(), 'run change f0e1d2c3 is failed');
fs.writeFileSync(cfgApprovalsFile, fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/(  watchdog-hourly:\n(?:    .*\n)*?)    approved_by:.*\n/, '$1'));
oneMessage('sent', await scan(), 'approval incomplete: watchdog-hourly is enabled');
stopBeforeSend();
oneMessage('a stop before the message', await scan(), 'approval incomplete: watchdog-hourly is enabled');
await quiet('after it');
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

    def test_a_steward_report_that_was_not_delivered_is_told_once_for_each_run(self):
        scenario("lost-deliver-failed", r"""
const row = (run, ago) => ({utc:iso(ago), workflow:'steward-retro', run, stage:'end', outcome:'deliver-failed', detail:'t3 exit 1'});
writeJsonl(wfLog, [row('run-one', 1000)]);
oneMessage('the first', await scan(), 'a notice was not delivered, so nobody knows what it said: steward-retro run run-one (deliver-failed)');
fs.appendFileSync(wfLog, JSON.stringify(row('run-one', 500)) + '\n');
await quiet('the same run again', 1);
fs.appendFileSync(wfLog, JSON.stringify(row('run-two', 400)) + '\n');
oneMessage('another run', await scan(), 'steward-retro run run-two (deliver-failed)');
await quiet('after it');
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
process.env.COORDINATOR_STATE_FILE = path.join(tmpRoot, 'STATE.md');
for (const round of ['first failure', 'failure after a good read']) {
  fs.mkdirSync(process.env.COORDINATOR_STATE_FILE); // a folder in its place: it is there and cannot be read
  oneMessage(round, await scan(), 'the watchdog cannot read a source, so stuck work there is not seen: coordinator: cannot read STATE.md');
  await quiet(round);
  fs.rmdirSync(process.env.COORDINATOR_STATE_FILE);
  await quiet('the source is back', 1);
}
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
const actionLog = path.join(tmpState, 'coordinator/actions.jsonl');
fs.mkdirSync(path.dirname(actionLog), {recursive:true});
const action = (action, repo, ts) => fs.appendFileSync(actionLog, JSON.stringify({ts, action, repo}) + '\n');
action('land', 'cartwmic/dotfiles', ago(5));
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

    def test_a_gap_is_one_more_line_in_the_message(self):
        self.gap("merge-gap-joined", r"""
github(3, ago(4));
failedRun('f0e1d2c3b4a5');
oneMessage('both', await scan(), 'run change f0e1d2c3 is failed', GAP);
await quiet('the same gap and run');
""")

    def test_an_unsent_gap_is_sent_at_the_next_scan(self):
        self.gap("merge-gap-unsent", r"""
github(3, ago(4));
setSendMode('fail');
oneMessage('not sent', await scan(), GAP);
setSendMode('ok');
oneMessage('sent at the next scan', await scan(), GAP);
await quiet('after it');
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


if __name__ == "__main__":
    unittest.main()
