"""The watchdog tells the Coordinator what it finds and never asks. Every test here runs the whole workflow, as T3 does every ten minutes."""
import re
import unittest

from harness_lib import REPO, WATCHDOG_END, WATCHDOG_SETUP, WF_DIR, run_harness


SETUP = WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
process.env.STEWARD_HOSTNAME = 'omarchy'; // the one host that checks main
const home = require('node:os').homedir();
if (!home.startsWith(tmpRoot)) fail('the test would use the real home');
const binHome = path.join(home, '.local/bin');
fs.mkdirSync(binHome, {recursive:true});
// The one program through which the watchdog can reach a model.
const modelCalls = path.join(tmpRoot, 'model-calls');
for (const name of ['WATCHDOG_TRIAGE_BIN', 'WATCHDOG_QUIET_BIN', 'WATCHDOG_AGENT_CHECK_BIN']) delete process.env[name];
fs.writeFileSync(path.join(binHome, 'agent-check'), `#!/bin/sh\necho "$@" >> '${modelCalls}'\ncat > /dev/null\n`, {mode:0o755});
const main = (line) => fs.writeFileSync(path.join(binHome, 'ci-main-status'), `#!/bin/sh\necho '${line}'\n`, {mode:0o755});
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

    def test_a_main_that_cannot_be_read_is_told_once(self):
        scenario("tells-unreadable-main", r"""
main('dotfiles: ERROR  no answer');
same(await look(), ['told', ['Watchdog: cannot read dotfiles main status', needs(MAIN_NEEDS)].join('\n')], 'unreadable');
same(await look(), ['healthy'], 'still unreadable');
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
rows(25 * HOUR);
same(await look(), ['healthy'], 'inside its limit');
rows(27 * HOUR);
const [outcome, text, ...more] = await look();
same([outcome, more.length], ['told', 0], 'one message');
if (!/^Watchdog: missed wake: steward-board-grooming .*\nWhat it needs: fix, restart or end what stopped\. The watchdog changed nothing\.$/.test(text)) fail(text);
setSendMode('fail'); // a second message would show, also an unsent one
same(await look(), ['healthy'], 'the same miss');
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


class SameThread(unittest.TestCase):
    def test_the_scan_and_the_decision_workflow_name_the_same_main_thread(self):
        found = [re.search(r'const MAIN_THREAD_ID = "([^"]+)"', path.read_text(encoding="utf-8")).group(1)
                 for path in (WF_DIR / "decision.ts", REPO / "dot_local/share/agent-harness/workflow_clients/watchdog-scan.ts")]
        self.assertEqual(found[0], found[1])


if __name__ == "__main__":
    unittest.main()
