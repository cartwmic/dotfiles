"""The watchdog tells the Coordinator what it finds and never asks. Every test here runs the whole workflow, as T3 does every ten minutes."""
import json
import os
import re
import subprocess
import time
import unittest

from harness_lib import REPO, WATCHDOG_END, WATCHDOG_SETUP, WF_DIR, run_harness


SETUP = WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.STEWARD_HOSTNAME = 'omarchy'; // the one host that checks main
process.env.WATCHDOG_MEMORY_EVENTS_PATH = ''; // isolate unrelated tests from live host cgroup memory.events
const home = require('node:os').homedir();
if (!home.startsWith(tmpRoot)) fail('the test would use the real home');
const binHome = path.join(home, '.local/bin');
fs.mkdirSync(binHome, {recursive:true});
// The one program through which the watchdog can reach a model.
const modelCalls = path.join(tmpRoot, 'model-calls');
for (const name of ['WATCHDOG_TRIAGE_BIN', 'WATCHDOG_AGENT_CHECK_BIN']) delete process.env[name];
fs.writeFileSync(path.join(binHome, 'agent-check'), `#!/bin/sh\necho "$@" >> '${modelCalls}'\ncat > /dev/null\n`, {mode:0o755});
const main = (text) => fs.writeFileSync(path.join(binHome, 'ci-main-status'), `#!/bin/sh\necho '${text}'\n`, {mode:0o755});
// Only the named schedules and the watchdog are approved, each at the time given for it, so no other schedule is missed, whatever the time of day.
const approve = (times = {}) => {
  const entry = (name) => new RegExp(`^  ${name}:\\n(?:    .*\\n)+`, 'm').exec(fs.readFileSync(approvalsPath, 'utf8'))[0];
  const entries = Object.entries(times).map(([name, time]) => entry(name).replace(/schedule: .*/, `schedule: "daily ${time}"`));
  fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), 'version: 1\nschedules:\n' + [entry(WD), ...entries].join(''));
};
const RED = 'dotfiles: RED  1 unhandled red(s) on main';
main('dotfiles: GREEN  abc1234');
const stateFile = path.join(opsDir, 'watchdog-alerted.json');
const saved = () => JSON.parse(fs.readFileSync(stateFile, 'utf8'));
// One look: how it ended and the messages it sent, those that failed too. Every message must go to the Coordinator, no look may open a card, and none may ask a model.
const look = async (payload = {}) => {
  const before = sends().length;
  const {result} = await runAsync(WD, payload);
  const sent = sends().slice(before);
  same([asks.length, calls(modelCalls), sent.filter(s => s.args[2] !== 'coord-thread').length], [0, [], 0], 'a card, a model call or another reader');
  return [result.outcome, ...sent.map(s => s.stdin.replace(/\n\n\[wd-stuck-work-[^\]]+\]$/, ''))];
};
const MAIN_NEEDS = 'look at main before the next merge: fix or revert what broke it, or find out why it has no record or cannot be read';
const STUCK_NEEDS = 'fix, restart or end what stopped';
const needs = (...what) => `What it needs: ${what.join('; ')}. The watchdog changed nothing.`;
const redNotice = [`Watchdog: ${RED}`, needs(MAIN_NEEDS)].join('\n');
"""


def scenario(name, body):
    run_harness(name, SETUP + body + WATCHDOG_END)


class BrokenMain(unittest.TestCase):
    def test_a_red_main_is_one_message_and_a_standing_one_is_silent(self):
        scenario("tells-red-main", r"""
same(await look(), ['healthy'], 'a green main');
main(RED);
same(await look(), ['told', redNotice], 'main breaks');
for (let i = 1; i <= 3; i++) same(await look(), ['healthy'], `still red, look ${i}`);
main('dotfiles: GREEN  abc1234');
same(await look(), ['healthy'], 'main is green again');
main(RED);
same(await look(), ['told', redNotice], 'main breaks again');
""")

    def test_a_red_main_is_told_with_its_failed_commits_and_what_to_do_about_them(self):
        scenario("tells-red-main-whole", r"""
const sha = (c) => c.repeat(40);
const failed = (run, c) => [
  `  run ${run} failed on ${sha(c).slice(0, 7)} Merge pull request #12: no later commit on main links it, no rerun passed`,
  '    to clear it, put this line in the pull request\'s description:', `      Handles: ${sha(c)}`, `    or rerun: \`gh run rerun ${run} --repo owner/dotfiles\``];
const lines = ['  Quicker: rerun it. No main run is going, so the rerun starts now.', ...failed('51493213183', 'a'), ...failed('51493213184', 'b'), '  a short sha does not count: the gate links only the full 40-character sha'];
const first = RED.replace('1 un', '2 un');
main([first, ...lines].join('\n').replaceAll("'", "'\\''"));
const whole = [`Watchdog: ${first}`, needs(MAIN_NEEDS), ...lines].join('\n');
setSendMode('fail');
same(await look(), ['notice-unsent', whole], 'the send fails');
setSendMode('ok');
same(await look(), ['told', whole], 'the next look sends every line');
same([scans()[0].mainAlerts, scans()[0].detail], [1, first], 'one fault, and its first line in the row of the look');
same(await look(), ['healthy'], 'still red');
main([first, ...lines.slice(1)].join('\n').replaceAll("'", "'\\''"));
same(await look(), ['healthy'], 'the same red with other advice');
""")

    def test_a_main_that_cannot_be_read_is_told_once(self):
        scenario("tells-unreadable-main", r"""
main('dotfiles: ERROR  no answer');
same(await look(), ['told', ['Watchdog: cannot read dotfiles main status: no answer', needs(MAIN_NEEDS)].join('\n')], 'unreadable error line');
same(await look(), ['healthy'], 'still unreadable');
fs.writeFileSync(path.join(binHome, 'ci-main-status'), '#!/bin/sh\necho "gh: connection refused" >&2\nexit 1\n', {mode:0o755});
same(await look(), ['told', ['Watchdog: cannot read dotfiles main status: gh: connection refused', needs(MAIN_NEEDS)].join('\n')], 'unreadable stderr');
same(await look(), ['healthy'], 'still same stderr');
""")

    def test_a_failed_send_is_sent_again_at_the_next_look_and_never_looks_like_success(self):
        scenario("tells-failed-send", r"""
main(RED);
setSendMode('fail');
same(await look(), ['notice-unsent', redNotice], 'the send fails');
same(saved().untold.main, [RED], 'the line is kept');
if (scans().at(-1).outcome !== 'candidates' || wdRows().some(r => r.outcome === 'told')) fail('a failed send looks like success');
setSendMode('ok');
same(await look(), ['told', redNotice], 'the next look');
same(await look(), ['healthy'], 'and then no more');
same(saved().untold, {main:[], stuck:[], marker:''}, 'nothing is left to tell');
""")

    def test_a_message_t3_took_without_an_answer_is_not_sent_twice(self):
        """T3 can take a message and still end the send with an error. Its own record says so."""
        scenario("tells-cut-off", r"""
process.env.ASK_OWNER_T3_DB = path.join(tmpRoot, 'record.sqlite');
const inRecord = (...texts) => makeT3Db(process.env.ASK_OWNER_T3_DB, {messages: texts.map((text, i) => ({id:'m'+i, thread:'coord-thread', role:'user', at:Date.now(), text}))});
inRecord();
main(RED);
setSendMode('fail');
same((await look())[0], 'notice-unsent', 'not in the record');
const [first] = sends().slice(-1);
inRecord('another message', first.stdin); // it shows up after the look has ended
same(await look(), ['told'], 'the next look finds it and sends nothing');
same(await look(), ['healthy'], 'and it is over');
""")


class OneMessage(unittest.TestCase):
    def test_everything_one_look_finds_is_one_whole_message(self):
        scenario("tells-all", r"""
main(RED);
const long = 'x'.repeat(600);
fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  failed  change  change x\n');
writeJsonl(wfLog, [{utc:iso(1000), workflow:'steward-retro', run:long, stage:'end', outcome:'deliver-failed', detail:'t3 exit 1'}, {utc:iso(1000), workflow:'change', stage:'end', outcome:'turn-failed'}]);
same(await look(), ['told', [
  `Watchdog: ${RED}`, needs(MAIN_NEEDS, STUCK_NEEDS),
  `- a notice was not delivered, so nobody knows what it said: steward-retro run ${long} (deliver-failed)`, '- run change f0e1d2c3 is failed',
].join('\n')], 'one message');
same(await look(), ['healthy'], 'nothing new');
""")

    def test_a_very_long_list_arrives_with_its_last_line(self):
        scenario("tells-long", r"""
fs.writeFileSync(t3ListFile, Array.from({length:700}, (_, i) => `${String(i).padStart(8, '0')}  failed  change  change x\n`).join(''));
const [outcome, text, ...more] = await look();
same([outcome, more.length], ['told', 0], 'one message');
if (text.length < 20_000) fail(`the list is too short to show a cut: ${text.length}`);
same(text.split('\n').slice(2), Array.from({length:699}, (_, i) => `- run change ${String(i + 1).padStart(8, '0')} is failed`), 'every line, the last one too');
""")

    def test_a_failure_nobody_must_act_on_is_a_log_row(self):
        scenario("tells-log-only", r"""
writeJsonl(wfLog, [{utc:iso(1000), workflow:'change', stage:'end', outcome:'turn-failed'}]);
same(await look(), ['info-logged'], 'a failed turn');
same([wdRows().at(-1).candidateCount, wdRows().at(-1).detail], [1, 'change end turn-failed'], 'its row');
""")

    def test_a_merge_with_no_record_is_one_message(self):
        scenario("tells-no-record", r"""
const upstream = newRepo(), repo = path.join(tmpRoot, 'audit-repo');
execFileSync('git', ['clone', '-q', upstream, repo]);
approve();
const git = (...args) => execFileSync('git', ['-C', upstream, ...args], {encoding:'utf8'}).trim();
Object.assign(process.env, {STEWARD_CHEZMOI_REPO: repo, WATCHDOG_MAIN_MERGE_AUDIT: '1'});
writeJsonl(path.join(tmpState, 'coordinator/actions.jsonl'), [{action:'land', outcome:'failed'}]);
same(await look(), ['healthy'], 'the first look pins the tip');
git('commit', '-q', '--allow-empty', '-m', 'unrecorded');
const now = Date.now();
process.env.WATCHDOG_NOW = String(now + HOUR);
same(await look(), ['told', [`Watchdog: main commit ${git('rev-parse', 'HEAD')} has no land or owner override record`, needs(MAIN_NEEDS)].join('\n')], 'an hour later');
process.env.WATCHDOG_NOW = String(now + 2 * HOUR);
same((await look()).length, 1, 'the same commit is not told again');
delete process.env.WATCHDOG_NOW;
""")


class DownSteward(unittest.TestCase):
    def test_a_steward_that_missed_its_run_is_one_message(self):
        scenario("tells-missed-steward", r"""
process.env.STEWARD_HOSTNAME = 'agent-host';
const everyWake = ['steward-token-efficiency', 'steward-token-burn-rate', 'steward-board-grooming', 'steward-board-gaps', 'link-renew-daily', WD];
const rows = (late) => writeJsonl(wfLog, everyWake.map((workflow) => ({utc: iso(workflow === 'steward-board-grooming' ? late : 1000), workflow, action:'scheduled-run', outcome:'precheck-quiet'})));
rows(1000);
same(await look(), ['healthy'], 'on time');
rows(27 * HOUR);
const [outcome, text, ...more] = await look();
same([outcome, more.length], ['told', 0], 'one message');
if (!/^Watchdog: missed wake: steward-board-grooming .*\nWhat it needs: fix, restart or end what stopped\. The watchdog changed nothing\.$/.test(text)) fail(text);
setSendMode('fail'); // a second message would show, also an unsent one
same(await look(), ['healthy'], 'the same miss');
""")


DAILY = r"""
process.env.STEWARD_HOSTNAME = 'agent-host';
const NAME = 'steward-board-grooming';
const MINUTE = 60_000;
// Its time of day was this long ago.
const dueAgo = (minutes) => approve({[NAME]: [new Date(Date.now() - minutes * MINUTE)].map(d => [d.getHours(), d.getMinutes()].map(n => String(n).padStart(2, '0')).join(':'))[0]});
const lastRow = (msAgo) => writeJsonl(wfLog, [{utc: iso(msAgo), workflow: NAME, action: 'scheduled-run', outcome: 'precheck-quiet'}]);
// The runs in T3's list, with the titles T3 gives them, by how long ago each started.
const byItsSchedule = (msAgo, status = 'running') => ({runId: `run-${msAgo}`, workflow: NAME, status, startedAt: iso(msAgo), title: `${NAME} trigger:${NAME}/daily:07:00:all:${iso(msAgo)}`});
const byHand = (msAgo, status = 'running') => ({...byItsSchedule(msAgo, status), title: `${NAME} try-${msAgo}`});
const inList = (...runs) => fs.writeFileSync(t3ListFile, JSON.stringify(runs));
const started = (...msAgo) => inList(...msAgo.map(ms => byItsSchedule(ms)));
// How a look ended, and the missed schedules in its message.
const misses = async () => { const [outcome, ...texts] = await look(); return [outcome, ...texts.flatMap(t => t.match(/missed wake: [\w-]+/g) ?? [])]; };
const MISSED = `missed wake: ${NAME}`;
started();
"""


class DailyLimit(unittest.TestCase):
    def test_a_daily_run_that_did_not_start_is_told_within_the_hour(self):
        """The run of the day before took two hours, so its row is only 22 hours old."""
        scenario("tells-daily-late", DAILY + r"""
lastRow(22 * HOUR);
dueAgo(30);
same(await misses(), ['healthy'], 'due 30 minutes ago');
dueAgo(45);
same(await misses(), ['told', MISSED], 'due 45 minutes ago');
same(await misses(), ['healthy'], 'the same miss');
started(MINUTE);
same(await misses(), ['healthy'], 'it starts late');
started();
lastRow(MINUTE);
same(await misses(), ['healthy'], 'it logs');
""")

    def test_a_run_that_started_on_time_is_no_miss_before_it_writes_its_row(self):
        scenario("tells-daily-running", DAILY + r"""
dueAgo(125);
lastRow(26 * HOUR);
started(2 * HOUR, 26 * HOUR);
same(await misses(), ['healthy'], 'it started and has no row after two hours');
started(26 * HOUR);
same(await misses(), ['told', MISSED], 'only the run of yesterday is in the list');
""")

    def test_a_run_started_by_hand_does_not_hide_the_missed_one(self):
        """A try-out writes no row in the log and sends nothing."""
        scenario("tells-daily-try-out", DAILY + r"""
dueAgo(45);
lastRow(24 * HOUR);
inList(byHand(30 * MINUTE), byItsSchedule(24 * HOUR, 'completed'));
same(await misses(), ['told', MISSED], 'a try-out 15 minutes after the missed run');
same(await misses(), ['healthy'], 'the same miss');
""")

    def test_a_scheduled_run_that_failed_and_is_repeated_by_hand_is_no_miss(self):
        scenario("tells-daily-repeated", DAILY + r"""
dueAgo(125);
const rows = (...more) => writeJsonl(wfLog, [{utc: iso(26 * HOUR), workflow: NAME, action: 'scheduled-run', outcome: 'precheck-quiet'}, ...more]);
const failed = [{utc: iso(110 * MINUTE), workflow: NAME, run: 'r1', action: 'scheduled-run', outcome: 'turn-failed'}, {utc: iso(109 * MINUTE), workflow: NAME, run: 'r1', stage: 'ask-owner', outcome: 'run-end-notified'}];
const repeat = byHand(20 * MINUTE);
rows(...failed);
inList(repeat, byItsSchedule(2 * HOUR, 'completed'));
same(await misses(), ['healthy'], 'it logged and told its failure, and the repeat runs');
rows();
inList(byItsSchedule(2 * HOUR, 'failed'));
same(await misses(), ['told'], 'it failed before its first row: the failed run is told, and no miss');
inList(repeat, byItsSchedule(2 * HOUR, 'failed'));
same(await misses(), ['healthy'], 'the repeat runs');
rows({utc: iso(MINUTE), workflow: NAME, action: 'scheduled-run', outcome: 'precheck-quiet'});
inList({...repeat, status: 'completed'});
same(await misses(), ['healthy'], 'the repeat logs');
""")

    def test_a_schedule_that_starts_every_day_and_never_logs_is_told_on_the_second_day(self):
        scenario("tells-daily-no-row", DAILY + r"""
dueAgo(125);
lastRow(50 * HOUR);
started(2 * HOUR, 26 * HOUR);
same(await misses(), ['told', MISSED], 'two starts and no row');
""")

    def test_the_old_limit_holds_while_the_list_cannot_be_read(self):
        scenario("tells-daily-no-list", DAILY + r"""
const unreadable = () => { process.env.WATCHDOG_T3_LIST_FILE = path.join(tmpRoot, 'absent-list'); };
dueAgo(45);
lastRow(25 * HOUR);
unreadable();
same(await misses(), ['told'], '25 hours after its last row: only the list is told');
lastRow(27 * HOUR);
same(await misses(), ['told', MISSED], '27 hours');
fs.rmSync(stateFile);
lastRow(25 * HOUR);
process.env.WATCHDOG_T3_LIST_FILE = t3ListFile;
same(await misses(), ['told', MISSED], 'the list is read: missed');
unreadable();
same(await misses(), ['told'], 'then it is not: only the list is told');
process.env.WATCHDOG_T3_LIST_FILE = t3ListFile;
same(await misses(), ['healthy'], 'and the miss is not told again');
""")

    def test_the_time_of_day_is_the_computers_own_also_when_the_clock_changes(self):
        scenario("tells-daily-clock", r"""
const {lastDue} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const due = (zone, at, time) => { process.env.TZ = zone; return new Date(lastDue(Date.parse(at), time)).toISOString(); };
const LA = 'America/Los_Angeles';
same([
  due('UTC', '2026-12-24T04:00:00Z', '04:00'), due('UTC', '2026-12-24T03:59:59Z', '04:00'), due(LA, '2026-12-24T12:30:00Z', '04:00'),
  due(LA, '2026-11-01T11:59:00Z', '04:00'), due(LA, '2026-11-01T12:00:00Z', '04:00'),
].map(at => at.slice(0, 16)), ['2026-12-24T04:00', '2026-12-23T04:00', '2026-12-24T12:00', '2026-10-31T11:00', '2026-11-01T12:00'], 'the last time due');
""")


PAGE = r"""
const PAGE_JOB = 'steward-retro-mistakes-report';
const DAY = 24 * HOUR;
approve({[PAGE_JOB]: '00:00'});
writeJsonl(wfLog, [{utc: iso(9 * DAY), workflow: PAGE_JOB, action: 'scheduled-run', outcome: 'precheck-quiet'}]); // it did not start for days: that is the same gap and no second line
const record = path.join(tmpState, 'mistakes-report', 'runs.jsonl');
const pages = (...rows) => { fs.mkdirSync(path.dirname(record), {recursive: true}); writeJsonl(record, rows); };
const page = (days, more = {}) => ({at: iso(days * DAY), published: true, ...more});
const day = (days) => iso(days * DAY).slice(0, 10);
const notice = (end) => ['told', [`Watchdog: the page of repeated failures (${PAGE_JOB}) ${end}`, needs(STUCK_NEEDS)].join('\n')];
const gap = (days) => `has not come for more than 2 days: the last one came on ${day(days)}; its rows in ~/.local/state/agent-ops/workflows.jsonl say why`;
"""


class RepeatedFailuresPage(unittest.TestCase):
    def test_a_page_missing_for_three_days_is_told_once_and_again_after_a_page_came(self):
        scenario("tells-page-gap", PAGE + r"""
pages(page(5), page(3), page(1, {published: false}));
same(await look(), notice(gap(3)), 'three days, and a try-out is no page');
same([scans().at(-1).mistakesPageStale, scans().at(-1).candidateCount], [1, 1], 'the row of the look');
same(await look(), ['healthy'], 'the same gap');
pages(page(3), page(2.1));
same(await look(), ['healthy'], 'a page came, also when somebody made it by hand');
same(saved().mistakesPage, '', 'the memory is cleared');
pages(page(2.3));
same(await look(), notice(gap(2.3)), 'the next gap');
pages(page(2.3), page(2.2));
same(await look(), notice(gap(2.2)), 'a newer page that no look saw while it was fresh: a new gap');
""")

    def test_only_the_host_of_the_job_is_told_also_while_it_is_switched_off(self):
        scenario("tells-page-host", PAGE + r"""
same(await look(), ['healthy'], 'no page yet');
const first = saved();
fs.writeFileSync(stateFile, JSON.stringify({...first, mistakesFirst: iso(9 * DAY)}));
same(await look(), notice(`has not come for more than 2 days: none came from this computer since ${day(9)}; its rows in ~/.local/state/agent-ops/workflows.jsonl say why`), 'nine days without a first page');
same(await look(), ['healthy'], 'told once');
pages(page(9));
process.env.STEWARD_HOSTNAME = 'agent-host';
same(await look(), ['healthy'], 'another host');
const file = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
const on = fs.readFileSync(file, 'utf8');
const off = on.replace(new RegExp(`(  ${PAGE_JOB}:\\n[\\s\\S]*?enabled: )true`), '$1false');
if (off === on) fail('the schedule is still on');
fs.writeFileSync(file, off);
same(await look(), ['healthy'], 'switched off on another host');
process.env.STEWARD_HOSTNAME = 'omarchy';
same(await look(), notice(`${gap(9).split(";")[0]}, and its schedule is switched off`), 'switched off');
fs.writeFileSync(file, on);
same(await look(), ['healthy'], 'the same gap, switched on');
""")

    @unittest.skipIf(os.geteuid() == 0, "root can read every file")
    def test_a_record_that_cannot_be_read_is_not_a_missing_page(self):
        scenario("tells-page-unreadable", PAGE + r"""
pages(page(9));
fs.chmodSync(record, 0);
const [outcome, text] = await look();
fs.chmodSync(record, 0o600);
same([outcome, text.includes('cannot read the record of the page of repeated failures'), text.includes('has not come')], ['told', true, false], 'the fault that is told');
""")


class Upgrade(unittest.TestCase):
    def test_an_old_state_file_loads_and_its_old_fields_drop_out(self):
        scenario("tells-old-state", r"""
fs.mkdirSync(opsDir, {recursive:true});
const delivery = (kind) => ({kind, marker:kind, dest:'coord-thread', attempt:1, anchor:'unknown', outcome:'pending', sentAt:Date.now()-HOUR, body:'stale', items:['x']});
fs.writeFileSync(stateFile, JSON.stringify({
  main:{fault:RED}, runs:{}, deliveries:['watchdog-alert','stuck-work','quiet'].map(delivery), readback:{failures:2}, cardReadbackFailures:1,
  untold:{main:[], stuck:['stalled thread one'], lostNotices:['stalled thread two']},
}));
main(RED);
same(await look(), ['told', ['Watchdog: stalled thread one', needs(STUCK_NEEDS), '- stalled thread two'].join('\n')], 'what was untold is told, the red main was told before, and no old notice is sent again');
const now = saved();
same([Object.keys(now).filter(k => /deliver|readback|lost/i.test(k)), now.main.fault, now.untold], [[], RED, {main:[], stuck:[], marker:''}], 'the state file afterwards');
same(await look(), ['healthy'], 'nothing is left');
""")

    def test_a_run_that_waited_on_an_old_card_ends_quietly_when_it_is_answered(self):
        """Its steps are replayed from before the change. No code reads the card any more, so its answer changes nothing."""
        scenario("tells-old-card", r"""
const zero = Object.fromEntries(['errorsLastHour','workflowFailures','crashedRuns','notifyFailures','traceErrors','planeSyncFailures','planeSyncStale','linksExpiring','missedWakes','incompleteApprovals','stalledThreads','sourceErrors','readbackFailures','cardReadbackFailures','cardNoticeFailures'].map(k => [k, 0]));
script.replayJournal = {
  'scan-recent-logs': {...zero, enabled:true, mainAlerts:1, candidateCount:1, details:RED, failureIds:[], stuck:[], quietItems:[], gates:{ran:true, ok:false, trackedAt:'2026-12-22T15:45:10.770Z', waitingThreads:[]}},
  'process-open-items': {ok:true, detail:'', tracked:0, sent:0, carded:0, cleared:0},
  'semantic-triage': {ok:true, severity:'warn', summary:'red', action:'investigate', detail:''},
  'resolve-thread': {ok:true, threadId:'coord-thread', source:'env'},
  'notify-coordinator-card': {ok:true},
  'notify-watchdog-alert': {notified:false, startedAtMs:1797954310914, reason:'', mover:'owner'},
  'watchdog-alert': {choice:'disable-all'},
};
same(await look(), ['info-logged'], 'the run ends');
""")


class Measure(unittest.TestCase):
    def test_the_command_in_the_readme_lists_every_kind_of_message_that_was_not_sent(self):
        readme = (REPO / "dot_local/share/agent-harness/README.md.tmpl").read_text(encoding="utf-8")
        program = re.search(r"^# their messages of the last 7 days that were not sent.*\njq -rs '(.+)' ~/\S+$", readme, re.M).group(1)

        def row(workflow, outcome, run=None, days=0, **more):
            return {"utc": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - days * 86400)), "workflow": workflow, "outcome": outcome, **({"run": run} if run else {}), **more}

        delivery = {"action": "watchdog-delivery"}
        unsent = [
            *(row("watchdog-hourly", "not-sent", kind=kind, **delivery) for kind in ("stuck-work", "no-alarm", "open-items", "allowance")),
            row("watchdog-hourly", "notice-unsent", action="scheduled-run"),
            row("watchdog-hourly", "delivery-error", stage="open-items", action="open-told"),
            row("steward-a", "notify-failed", "lost"), row("steward-obligations", "deliver-failed", "undelivered"), row("link-renew-daily", "notify-failed", "links"),
            row("steward-a", "flagged", "stopped"), row("steward-a", "flagged"), row("steward-a", "relay-queued-timeout", "open"),
        ]
        others = [
            row("watchdog-hourly", "sent", kind="no-alarm", **delivery), row("watchdog-hourly", "told", action="scheduled-run"),
            row("steward-a", "flagged", "sent"), row("steward-a", "run-end-notified", "sent"), row("steward-obligations", "flagged", "delivered"), row("steward-obligations", "delivered", "delivered"),
            row("steward-a", "relay-queued-timeout", "late"), row("steward-a", "run-end-notified", "late"), row("steward-a", "healthy", "quiet"),
            row("steward-a", "flagged", "old", days=8), row("land", "notify-failed", "land"), row("land", "run-end-notified"), {"outcome": "x"},
        ]
        done = subprocess.run(["jq", "-rs", program], input="\n".join(json.dumps(r) for r in others + unsent), capture_output=True, text=True, check=True)
        self.assertEqual([(line.split("\t")[1], line.split("\t")[4]) for line in done.stdout.splitlines()], [(r["workflow"], r["outcome"]) for r in unsent])


class MemoryLimit(unittest.TestCase):
    def test_memory_limit_hits_logged_and_three_scans_over_1000_alert_coordinator_once(self):
        scenario("memory-limit-hits", r"""
const memFile = path.join(tmpRoot, 'memory.events');
const setHigh = (n) => fs.writeFileSync(memFile, `low 0\nhigh ${n}\nmax 0\noom 0\n`);
process.env.WATCHDOG_MEMORY_EVENTS_PATH = memFile;

// 1. Baseline seeds lastHigh -> delta 0, streak 0, quiet.
setHigh(5000);
same(await look(), ['healthy'], 'baseline scan is quiet');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [0, 0], 'baseline logs 0 hits');

// 2. Exactly 1,000 is not above 1,000 -> streak stays 0.
setHigh(6000);
same(await look(), ['healthy'], 'exactly 1000 does not advance streak');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [1000, 0], 'equality boundary logged');

// 3. Two high scans followed by an unreadable gap reset baseline/streak so combined intervals never false-alert.
setHigh(7200);
same(await look(), ['healthy'], 'streak 1 is quiet');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [1200, 1], 'streak 1 logged');

setHigh(8500);
same(await look(), ['healthy'], 'streak 2 is quiet');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [1300, 2], 'streak 2 logged');

fs.unlinkSync(memFile);
same(await look(), ['healthy'], 'missing memory.events resets baseline and streak');
setHigh(10500);
same(await look(), ['healthy'], 'first scan after gap starts fresh baseline (delta 0)');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [0, 0], 'fresh baseline after gap');

// 4. Three uninterrupted scans > 1,000 alert Coordinator once (never Main); fourth stays quiet.
setHigh(11700);
same(await look(), ['healthy'], 'new streak 1 quiet');
setHigh(13000);
same(await look(), ['healthy'], 'new streak 2 quiet');
setHigh(14400);
const third = await look();
same(third[0], 'told', 'streak 3 alerts Coordinator');
if (!third[1].includes('agents hit their memory limit (app-t3code.slice) above 1,000 times for 3 scans in a row (since the previous scan: 1,400)')) fail(`unexpected notice: ${third[1]}`);

setHigh(16000);
same(await look(), ['healthy'], 'streak 4 stays quiet during same episode');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [1600, 4], 'streak 4 logged');

// 5. Dropping to <= 1,000 resets streak so a second episode alerts again; counter reset logs 0.
setHigh(16100);
same(await look(), ['healthy'], 'drop below 1000 resets streak');
setHigh(50);
same(await look(), ['healthy'], 'cgroup counter reset logs 0 and stays quiet');
same([scans().at(-1).memoryLimitHits, scans().at(-1).memoryLimitStreak], [0, 0], 'counter reset delta 0');

setHigh(1150);
same(await look(), ['healthy'], 'second episode streak 1');
setHigh(2350);
same(await look(), ['healthy'], 'second episode streak 2');
setHigh(3650);
const secondEp = await look();
same(secondEp[0], 'told', 'second episode alerts Coordinator again on streak 3');
""")

    def test_processes_ended_at_the_ceiling_and_a_lost_guarantee_are_told_once(self):
        scenario("memory-ceiling", r"""
const memFile = path.join(tmpRoot, 'memory.events');
const root = path.join(tmpRoot, 'cgroup');
const mounts = path.join(tmpRoot, 'mountinfo');
const bootFile = path.join(tmpRoot, 'boot_id');
fs.writeFileSync(bootFile, 'boot-a\n');
fs.mkdirSync(path.join(root, 'user.slice'), { recursive: true });
const setEnded = (n) => fs.writeFileSync(memFile, `low 0\nhigh 0\nmax 0\noom ${n}\noom_kill ${n}\n`);
const setOption = (on) => fs.writeFileSync(mounts, `47 45 0:29 / /sys rw - sysfs sysfs rw\n48 45 0:30 / /sys/fs/cgroup rw,nosuid shared:8 - cgroup2 cgroup2 rw${on ? ',memory_recursiveprot' : ''}\n`);
const setLow = (n) => fs.writeFileSync(path.join(root, 'user.slice/memory.low'), `${n}\n`);
Object.assign(process.env, { WATCHDOG_MEMORY_EVENTS_PATH: memFile, WATCHDOG_CGROUP_ROOT: root, WATCHDOG_MOUNTINFO_PATH: mounts, WATCHDOG_BOOT_ID_PATH: bootFile });

setEnded(8); setLow(0); setOption(false);
same(await look(), ['healthy'], 'the first look only remembers the count, and no guarantee is set, so the option is not missed');
setEnded(11);
const ended = await look();
same(ended[0], 'told', 'ended processes are told');
if (!ended[1].includes('Linux ended 3 of their processes since the previous scan')) fail(`unexpected notice: ${ended[1]}`);
same(scans().at(-1).memoryEnded, 3, 'and logged');
same(await look(), ['healthy'], 'the same count is not told again');

setLow(2684354560);
const lost = await look();
same(lost[0], 'told', 'a guarantee without the option is told');
if (!lost[1].includes('memory_recursiveprot is gone')) fail(`unexpected notice: ${lost[1]}`);
same(await look(), ['healthy'], 'once');
setOption(true);
same(await look(), ['healthy'], 'the option is back');
setOption(false);
same((await look())[0], 'told', 'and a second loss is told again');
setEnded(0);
same(await look(), ['healthy'], 'a restart sets the count back to 0: nothing to tell');
setEnded(9);
await look();
fs.unlinkSync(memFile);
await look();
setEnded(10);
same((await look())[1].includes('Linux ended 1 of their processes'), true, 'a scan that could not read the count keeps the last one');
setEnded(2);
same((await look())[1].includes('Linux ended 2 of their processes'), true, 'a lower count after a restart: all of it is new');
fs.writeFileSync(bootFile, 'boot-b\n');
same((await look())[1].includes('Linux ended 2 of their processes'), true, 'the same count after a restart: all of it is new');
same(await look(), ['healthy'], 'and told once');
""")


class SameThread(unittest.TestCase):
    def test_the_shared_sender_and_the_decision_workflow_name_the_same_main_thread(self):
        found = [re.search(r'const MAIN_THREAD_ID = "([^"]+)"', path.read_text(encoding="utf-8")).group(1)
                 for path in (WF_DIR / "decision.ts", REPO / "dot_local/share/agent-harness/workflow_clients/ask-owner.ts")]
        self.assertEqual(found[0], found[1])


if __name__ == "__main__":
    unittest.main()
