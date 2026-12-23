#!/usr/bin/env python3
"""The watchdog's warning before an allowance runs out, through whole watchdog runs: the real check, a stand-in `t3` with made-up numbers, and a recorder in place of Main.

    python3 tests/t3-workflows/test_allowance_warning.py -v
"""
import unittest

from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness

SETUP = WATCHDOG_SETUP + r"""
const { MAIN_THREAD_ID } = loadTs(path.join(repoRoot, 'dot_local/share/agent-harness/workflow_clients/watchdog-scan.ts'), { T3: {} });
process.env.TZ = 'UTC';
reset();
setSendMode('ok');
process.env.STEWARD_HOSTNAME = 'omarchy';
process.env.STEWARD_CHECKS_DIR = path.join(repoRoot, 'dot_local/share/steward-checks');
// Only the watchdog is approved, so days of made-up time bring no "missed wake" of another schedule.
const approvals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.writeFileSync(approvals, 'version: 1\nschedules:\n' + /^  watchdog-hourly:\n(?:    .*\n)+/m.exec(fs.readFileSync(approvals, 'utf8'))[0]);
const reply = path.join(tmpRoot, 'usage.json');
// `t3 thread show` gives back what was sent, as T3 does, so the watchdog's receipt check finds each message. `lost` hides them.
let lost = false;
const shown = path.join(tmpRoot, 'shown.json');
const t3Usage = (body) => { process.env.WATCHDOG_T3_BIN = fakeBin('t3-usage', `[ "$1 $2" = "thread show" ] && exec cat '${shown}'\n[ "$1 $2" = "usage limits" ] || exit 1\n${body}`); };
const START = Date.parse('2026-12-20T12:00:00.000Z');
let hour = 0;
const at = (h) => new Date(START + h * HOUR).toISOString();
const watchdogEnv = path.join(tmpCfg, 'agent-harness', 'watchdog.env');
// The made-up numbers: { driver, label, kind, used, reset (the hour), age (hours) }.
const show = (...all) => {
  fs.writeFileSync(reply, JSON.stringify({ accounts: all.map((a) => ({ id: a.driver, driver: a.driver, email: a.driver + '@example.test', plan: 'Pro',
    limits: { checkedAt: at(hour - (a.age ?? 0)), windows: [{ kind: a.kind ?? 'weekly', label: a.label ?? 'Weekly', usedPercent: a.used, resetsAt: at(a.reset) }] } })) }));
  t3Usage(`cat '${reply}'`);
};
const sends = () => calls(t3SendLog).map((l) => JSON.parse(l)).filter((s) => s.args.includes('send'));
const row = () => logRows().filter((r) => r.action === 'allowances').at(-1);
// One run at `hour`; gives the messages it sent, without the receipt mark.
async function scan(input = {}) {
  process.env.WATCHDOG_NOW = String(START + hour * HOUR);
  const before = sends().length;
  fs.writeFileSync(shown, JSON.stringify({ messages: lost ? [] : sends().map((s, i) => ({ role: 'user', runId: `run-${i}`, text: s.stdin })) }));
  const { result } = await runAsync(WD, input);
  const sent = sends().slice(before);
  for (const s of sent) if (!s.args.includes(MAIN_THREAD_ID)) fail(`sent to another thread: ${JSON.stringify(s)}`);
  return { result, texts: sent.map((s) => s.stdin.replace(/\n\n\[wd-allowance-[^\]]+\]$/, '')) };
}
"""


def run(name, body):
    run_harness(f"allowance-{name}", SETUP + body + WATCHDOG_END)


class AllowanceWarning(unittest.TestCase):
    def test_a_pace_that_ends_before_the_reset_is_told_once_then_when_used_up_and_again_after_the_reset(self):
        run("pace", r"""
const messages = [];
for (; hour <= 41; hour += 1) {   // 40% used at the start and 1.5 points an hour: empty at hour 40, and the reset is at hour 60
  show({ driver: 'claudeAgent', used: Math.min(100, 40 + 1.5 * hour), reset: 60 });
  const { texts, result } = await scan();
  same([result.outcome, result.candidateCount], ['healthy', 0], 'an allowance is never a fault of the watchdog');
  for (const t of texts) messages.push([hour, t]);
}
same(messages, [
  [18, "At the pace of the last day, Claude's weekly allowance runs out on Tuesday 22 December at 04:00, before it resets on Wednesday 23 December at 00:00. It has 33% left."],
  [40, "Claude's weekly allowance is used up. It comes back on Wednesday 23 December at 00:00."],
], 'one message, then one when it is used up');
hour = 100;
show({ driver: 'claudeAgent', used: 95, reset: 60 + 168 });
same((await scan()).texts.length, 1, 'a new message after the reset');
same([row().outcome, row().warnings.length, row().allowances[0].left], ['warned', 1, 5], 'the warning and the reading are on the row');
""")

    def test_below_ten_percent_is_told_and_five_hours_old_or_short_allowances_are_not(self):
        run("low", r"""
show({ driver: 'codex', used: 92, reset: 48 }, { driver: 'cursor', used: 100, reset: 48, age: 3 }, { driver: 'antigravity', kind: 'session', label: 'Session', used: 100, reset: 3 });
same((await scan()).texts, ["Codex's weekly allowance has 8% left and resets on Tuesday 22 December at 12:00. How long it will last is not known yet."], 'only Codex');
same(row().allowances.map((a) => [a.name, a.state, a.why]), [['Codex weekly allowance', 'low', undefined], ['Cursor weekly allowance', 'not known', 'the reading is 3.0 hours old']], 'the old reading is on the row');
hour = 0.5;
const rows = logRows().filter((r) => r.action === 'allowances').length;
await scan();
same(logRows().filter((r) => r.action === 'allowances').length, rows, 'one reading an hour, though the watchdog runs every ten minutes');
""")

    def test_an_early_reset_starts_a_new_period(self):
        run("early-reset", r"""
show({ driver: 'codex', used: 95, reset: 100 });
same((await scan()).texts.length, 1, 'low');
hour = 1;
show({ driver: 'codex', used: 2, reset: 100 });   // a free reset was used, and T3 still shows the old reset time
same((await scan()).texts, [], 'plenty left');
hour = 2;
show({ driver: 'codex', used: 93, reset: 100 });
same((await scan()).texts.length, 1, 'low again in the new period');
same(row().allowances[0].perDay, null, 'no pace across the fall');
""")

    def test_a_t3_that_fails_leaves_the_rest_of_the_watchdog_as_it_was(self):
        run("broken", r"""
const others = async () => { const before = logRows().length; const { result, texts } = await scan(); return { result, texts, rows: logRows().slice(before).filter((r) => r.action !== 'allowances').map(({ utc, id, duration_ms, ...r }) => r) }; };
show({ driver: 'codex', used: 95, reset: 100 });
process.env.STEWARD_HOSTNAME = 'agent-host';
same([(await others()).texts, row()], [[], undefined], 'nothing on another computer');
process.env.STEWARD_HOSTNAME = 'omarchy';
process.env.STEWARD_CHECKS_DIR = '/nonexistent';
const without = await others();
same([without.texts, row()], [[], undefined], 'nothing where the check is not installed');
process.env.STEWARD_CHECKS_DIR = path.join(repoRoot, 'dot_local/share/steward-checks');
for (const [body, why] of [['exit 1', 'exit 1'], ['echo rubbish', 'reply not understood'], ['kill -9 $$', 'could not be started']]) {
  hour += 1;
  t3Usage(body);
  const got = await others();
  same([got.result.outcome, got.texts], [without.result.outcome, []], `${why}: the run is as healthy as without it`);
  same(got.rows.map((r) => r.outcome), without.rows.map((r) => r.outcome), `${why}: every other row is there`);
  same([row().outcome, row().hub, row().allowances.map((a) => a.state)], ['unavailable', 'not-configured', ['not known']], `${why}: the row says so`);
}
hour += 1;
const checks = path.join(tmpRoot, 'broken-checks');
fs.mkdirSync(checks);
fs.writeFileSync(path.join(checks, 'allowance-check.ts'), 'throw new Error("boom");');
process.env.STEWARD_CHECKS_DIR = checks;
same([(await others()).result.outcome, row().outcome], [without.result.outcome, 'unavailable'], 'a check that breaks is a row too');
""")

    def test_off_sends_nothing_and_a_message_that_was_not_sent_is_tried_again(self):
        run("off", r"""
show({ driver: 'codex', used: 95, reset: 100 });
fs.writeFileSync(watchdogEnv, 'OTHER=1\n');
fs.appendFileSync(watchdogEnv, 'STEWARD_WATCHDOG_ALLOWANCES=0\n');   // the way off in docs/allowance-warning.md
same([(await scan()).texts, row().outcome], [[], 'off'], 'off');
same([(await scan({ allowanceTest: true })).texts, row().outcome], [[], 'off'], 'off also holds the test back');
fs.appendFileSync(watchdogEnv, 'STEWARD_WATCHDOG_ALLOWANCES=1\n');   // and back on
hour = 1;
setSendMode('fail');
await scan();
same(row().outcome, 'not-sent', 'the send failed');
hour = 2;
setSendMode('ok');
same((await scan()).texts.length, 1, 'told in the next hour');
hour = 3;
same((await scan()).texts, [], 'once');
hour = 20;
show({ driver: 'codex', used: 100, reset: 100 });
same((await scan()).texts.length, 1, 'used up');
lost = true;
hour = 21;
same((await scan()).texts, ["Codex's weekly allowance is used up. It comes back on Thursday 24 December at 16:00."], 'a message that never showed up in Main is sent a second time, as every watchdog notice is');
hour = 22;
same((await scan()).texts, [], 'and not a third');
""")

    def test_the_forced_test_is_marked_and_hides_no_real_warning(self):
        run("test", r"""
show({ driver: 'claudeAgent', used: 95, reset: 100 });
const { result, texts } = await scan({ allowanceTest: true });
same(result.outcome, 'allowance-test:warned', 'the outcome');
same(texts, ["TEST: nothing is wrong, this only shows that allowance warnings arrive here. Claude's weekly allowance has 5% left and resets on Thursday 24 December at 16:00."], 'the message');
same([row().test, scans().length], [true, 0], 'it is on the log as a test, and nothing else ran');
same((await scan()).texts.length, 1, 'the real warning still comes, in the same hour');
""")


if __name__ == "__main__":
    unittest.main()
