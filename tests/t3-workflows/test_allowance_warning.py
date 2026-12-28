#!/usr/bin/env python3
"""The watchdog's allowance warnings and pace-check tick, through whole watchdog runs.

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
process.env.WATCHDOG_PACE_CHECK_BIN = path.join(tmpRoot, 'missing-pace-check');
const approvals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.writeFileSync(approvals, 'version: 1\nschedules:\n' + /^  watchdog-hourly:\n(?:    .*\n)+/m.exec(fs.readFileSync(approvals, 'utf8'))[0]);
const reply = path.join(tmpRoot, 'usage.json');
const t3Usage = (body) => { process.env.WATCHDOG_T3_BIN = fakeBin('t3-usage', `[ "$1 $2" = "usage limits" ] || exit 1\n${body}`); };
const START = Date.parse('2026-12-20T12:00:00.000Z');
let hour = 0;
const at = (h) => new Date(START + h * HOUR).toISOString();
const watchdogEnv = path.join(tmpCfg, 'agent-harness', 'watchdog.env');
const show = (...all) => {
  fs.writeFileSync(reply, JSON.stringify({ accounts: all.map((a) => ({ id: a.driver, driver: a.driver, email: a.driver + '@example.test', plan: 'Pro',
    limits: { checkedAt: at(hour - (a.age ?? 0)), windows: [{ kind: a.kind ?? 'weekly', label: a.label ?? 'Weekly', usedPercent: a.used, resetsAt: at(a.reset) }] } })) }));
  t3Usage(`cat '${reply}'`);
};
const sends = () => calls(t3SendLog).map((l) => JSON.parse(l)).filter((s) => s.args.includes('send'));
const row = () => logRows().filter((r) => r.action === 'allowances').at(-1);
async function scan(input = {}) {
  process.env.WATCHDOG_NOW = String(START + hour * HOUR);
  const before = sends().length;
  const { result } = await runAsync(WD, input);
  const sent = sends().slice(before);
  const strip = (s) => s.stdin.replace(/\n\n\[wd-(?:allowance|pace-check)-[^\]]+\]$/, '');
  const allowed = input.allowanceTest ? [MAIN_THREAD_ID] : [MAIN_THREAD_ID, process.env.AGENT_COORDINATOR_THREAD_ID];
  for (const s of sent) if (!allowed.some((t) => s.args.includes(t))) fail(`sent to unexpected thread: ${JSON.stringify(s)}`);
  const main = sent.filter((s) => s.args.includes(MAIN_THREAD_ID)).map(strip);
  const coord = sent.filter((s) => s.args.includes(process.env.AGENT_COORDINATOR_THREAD_ID)).map(strip);
  return { result, texts: main, coord };
}
"""


def run(name, body):
    run_harness(f"allowance-{name}", SETUP + body + WATCHDOG_END)


class AllowanceWarning(unittest.TestCase):
    def test_hourly_pace_notices_are_retired(self):
        run("no-hourly-pace", r"""
for (let i = 0; i <= 12; i += 1) {
  hour = i / 2;
  show({ driver: 'codex', used: 10 + 5 * hour, reset: 30 });
  const { texts, coord } = await scan();
  same([texts, coord], [[], []], `hour ${hour} sends no hourly pace notice`);
}
""")

    def test_an_expected_reset_and_the_part_to_keep_change_the_allowed_pace(self):
        run("expected", r"""
const file = path.join(process.env.XDG_STATE_HOME, 'steward-checks', 'allowances', 'expected.json');
fs.mkdirSync(path.dirname(file), { recursive: true });
fs.writeFileSync(file, JSON.stringify({ codex: { resetsAt: at(20), keep: 10 } }));
show({ driver: 'codex', used: 30, reset: 160 });
await scan();
same([row().allowances[0].mayUsePerHour, row().allowances[0].expected.keep], [3, 10], '60 points in 20 hours');
fs.writeFileSync(file, '{"codex": 1');
hour = 0.2;
await scan();
same([row().expectedResets, row().allowances[0].mayUsePerHour], ['not understood', 0.44], 'a broken file is said on the row and stops nothing');
""")

    def test_below_ten_percent_is_told_and_used_up_and_five_hours_old_or_short_allowances_are_not(self):
        run("low", r"""
show({ driver: 'codex', used: 92, reset: 48 }, { driver: 'cursor', used: 100, reset: 48, age: 3 }, { driver: 'antigravity', kind: 'session', label: 'Session', used: 100, reset: 3 });
const both = await scan();
const text = ["Codex's weekly allowance has 8% left and resets on Tuesday 22 December at 12:00. How long it will last is not known yet."];
same([both.texts, both.coord], [text, text], 'only Codex, to both');
same(row().allowances.map((a) => [a.name, a.state, a.why]), [['Codex weekly allowance', 'low', undefined], ['Cursor weekly allowance', 'not known', 'the reading is 3.0 hours old']], 'the old reading is on the row');
hour = 1 / 6;
const rows = logRows().filter((r) => r.action === 'allowances').length;
same((await scan()).texts, [], 'told once');
same(logRows().filter((r) => r.action === 'allowances').length, rows + 1, 'a reading with every ten-minute run');
""")

    def test_quiet_hours_log_all_three_rates_for_claude_antigravity_and_codex(self):
        run("quiet-rates", r"""
for (; hour <= 2; hour += 1) {
  show(
    { driver: 'claudeAgent', used: 10 + 0.5 * hour, reset: 100 },
    { driver: 'antigravity', used: 20 + 0.25 * hour, reset: 100 },
    { driver: 'codex', used: 30 + 0.2 * hour, reset: 100 },
  );
  const { texts, coord } = await scan();
  same([texts, coord], [[], []], `quiet hour ${hour}`);
}
same(row().outcome, 'ok', 'quiet hour logs ok');
same(
  row().allowances.map((a) => [a.name, a.state, a.perHour, a.mayUsePerHour, a.headroomPerHour]),
  [
    ['Claude weekly allowance', 'ok', 0.5, 0.91, 0.41],
    ['Antigravity weekly allowance', 'ok', 0.25, 0.81, 0.56],
    ['Codex weekly allowance', 'ok', 0.2, 0.71, 0.51],
  ],
  'quiet hour retains pace, budget and headroom for Claude, Antigravity and Codex',
);
""")

    def test_an_early_reset_starts_a_new_period(self):
        run("early-reset", r"""
show({ driver: 'codex', used: 95, reset: 100 });
same((await scan()).texts.length, 1, 'low');
hour = 1;
show({ driver: 'codex', used: 2, reset: 100 });
same((await scan()).texts, [], 'plenty left');
same(row().allowances[0].perDay, null, 'no pace across the fall');
hour = 2;
show({ driver: 'codex', used: 93, reset: 100 });
same((await scan()).texts.length, 1, 'low again in the new period');
same([row().allowances[0].perHour, row().allowances[0].basisHours], [91, 1], 'pace uses only readings after the early reset');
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
fs.appendFileSync(watchdogEnv, 'STEWARD_WATCHDOG_ALLOWANCES=0\n');
same([(await scan()).texts, row().outcome], [[], 'off'], 'off');
same([(await scan({ allowanceTest: true })).texts, row().outcome], [[], 'off'], 'off also holds the test back');
fs.appendFileSync(watchdogEnv, 'STEWARD_WATCHDOG_ALLOWANCES=1\n');
hour = 1;
setSendMode('not coord-thread');
const partial = await scan();
same([row().outcome, partial.texts.length], ['not-sent', 1], 'Main got it, Coordinator failed -> not-sent');
hour = 2;
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread-v2';
show({ driver: 'codex', used: 95, reset: 100, age: 3 });
setSendMode('ok');
const retried = await scan();
same([row().outcome, retried.texts.length, retried.coord.length], ['warned', 0, 1], 'retry sends to new Coordinator address even when reading is stale');
hour = 3;
show({ driver: 'codex', used: 95, reset: 100 });
const quiet = await scan();
same([quiet.texts, quiet.coord], [[], []], 'once to each');
hour = 4;
show({ driver: 'codex', used: 2, reset: 100 });
await scan();
hour = 5;
show({ driver: 'codex', used: 92, reset: 100 });
setSendMode('not coord-thread-v2');
const partial2 = await scan();
same([row().outcome, partial2.texts.length], ['not-sent', 1], 'second partial send');
hour = 6;
show({ driver: 'codex', used: 2, reset: 100 });
await scan();
hour = 7;
show({ driver: 'codex', used: 94, reset: 100 });
setSendMode('ok');
const bothAgain = await scan();
same([bothAgain.texts.length, bothAgain.coord.length], [1, 1], 'after free reset, both get the below-10 warning only');
hour = 20;
show({ driver: 'codex', used: 100, reset: 100 });
const empty = await scan();
same([empty.texts.length, empty.coord.length], [1, 1], 'used up to both');
hour = 21;
const after = await scan();
same([after.texts, after.coord], [[], []], 'and that once');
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

    def test_pace_check_tick_delivers_top_only_unranked_and_room_offers(self):
        run("pace-tick", r"""
const tickFile = path.join(tmpRoot, 'tick.json');
const setTick = (obj) => fs.writeFileSync(tickFile, JSON.stringify(obj));
const paceBin = fakeBin('pace-check', `[ "$1 $2" = "tick --json" ] || exit 2\ncat '${tickFile}'`);
const paceRows = () => logRows().filter((r) => r.action === 'pace-check');
show({ driver: 'codex', used: 40, reset: 100 });
process.env.WATCHDOG_PACE_CHECK_BIN = paceBin;
setTick({
  utc: at(0),
  off: false,
  released: ['t-1'],
  held: ['t-2'],
  unranked: [{ thread: 't-new', title: 'New lead', plan: 'codex', model: 'gpt-6.3-astra', created_at: at(0) }],
  top_only_alerts: ['Pace check: codex is over pace with only top-ranked work running; nothing was held.'],
  room_offers: ['Pace check: 1 chat(s) held on codex; antigravity has room if you want to move a lead.'],
  paces: [],
});
const got = await scan();
same(got.texts, [], 'Main hears nothing from pace-check tick');
same(got.coord.length, 3, 'Coordinator gets top-only alert, room offer, and unranked list');
if (!got.coord[0].includes('only top-ranked work running')) fail(got.coord[0]);
if (!got.coord[1].includes('antigravity has room')) fail(got.coord[1]);
if (!got.coord[2].includes('t-new (codex): New lead')) fail(got.coord[2]);
same(paceRows().at(-1).outcome, 'told', 'logged as told');

setTick({ utc: at(1), off: true, released: [], held: [], unranked: [], top_only_alerts: [], room_offers: [], paces: [] });
hour = 1;
const offGot = await scan();
same([offGot.coord, paceRows().at(-1).outcome], [[], 'off'], 'off state is quiet and logged');
""")


if __name__ == "__main__":
    unittest.main()
