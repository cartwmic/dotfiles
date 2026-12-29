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
process.env.WATCHDOG_PACE_CHECK_BIN = path.join(tmpRoot, 'missing-pace-check');
process.env.RESET_BEACON_URL = '';
process.env.CODEX_RESETS_URL = '';
// Only the watchdog is approved, so days of made-up time bring no "missed wake" of another schedule.
const approvals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.writeFileSync(approvals, 'version: 1\nschedules:\n' + /^  watchdog-hourly:\n(?:    .*\n)+/m.exec(fs.readFileSync(approvals, 'utf8'))[0]);
const reply = path.join(tmpRoot, 'usage.json');
const t3Usage = (body) => { process.env.WATCHDOG_T3_BIN = fakeBin('t3-usage', `[ "$1 $2" = "usage limits" ] || exit 1\n${body}`); };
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
// One run at `hour`; gives the messages sent per target (each without its trailing mark), and `texts` for Main.
async function scan(input = {}) {
  process.env.WATCHDOG_NOW = String(START + hour * HOUR);
  const before = sends().length;
  const { result } = await runAsync(WD, input);
  const sent = sends().slice(before);
  const strip = (s) => s.stdin.replace(/\n\n\[wd-allowance-[^\]]+\]$/, '');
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
    def test_the_coordinator_hears_a_pace_outside_its_range_and_its_return_and_main_does_not(self):
        run("pace", r"""
const heard = [];
for (let i = 0; i <= 16 * 6; i += 1) {   // 3 points an hour are allowed; 8 are used from hour 2 to 4, and none from hour 8 to 12, then 4
  hour = i / 6;
  const used = 10 + 3 * Math.min(hour, 2) + 8 * Math.max(0, Math.min(hour, 4) - 2) + 2.5 * Math.max(0, Math.min(hour, 8) - 4) + 4 * Math.max(0, hour - 12);
  show({ driver: 'codex', used: Math.floor(used + 1e-9), reset: 30 });
  const { texts, coord, result } = await scan();
  same([result.outcome, result.candidateCount], ['healthy', 0], 'an allowance is never a fault of the watchdog');
  for (const t of texts) heard.push([hour, 'main', t]);
  for (const t of coord) heard.push([hour, 'coordinator', t]);
}
const short = heard.map(([, to, t]) => `${to}: ${/is (back|used too \w+)/.exec(t)[1]}`);
same(short, ['coordinator: used too fast', 'coordinator: back', 'coordinator: used too slowly', 'coordinator: back'], 'who hears what');
if (heard[0][0] <= 2 || heard[0][0] > 3) fail(`too fast was told at hour ${heard[0][0]}`);
if (!/points an hour over the last .*, may use .*Shift about .* points an hour away/.test(heard[0][2])) fail(heard[0][2]);
const changes = logRows().filter((r) => r.action === 'allowances').flatMap((r) => r.paceChanges);
same(changes.map((c) => c.to), ['too fast', 'in', 'too slow', 'in'], 'every change is on the log with its minutes');
""")

    def test_watchdog_collects_recovery_only_and_reports_a_failed_tick(self):
        run("collect-recovery", r"""
const sender = path.join(clients,'notice_delivery.py');
fs.copyFileSync(path.join(repoRoot,'dot_local/share/agent-harness/workflow_clients/notice_delivery.py'), sender);
fs.copyFileSync(path.join(repoRoot,'dot_local/share/agent-harness/workflow_clients/notice_usage.py'),path.join(clients,'notice_usage.py'));
const state = path.join(tmpState,'agent-ops');
fs.mkdirSync(state,{recursive:true});
fs.writeFileSync(path.join(state,'notice-minutes'),'20');
const heard=[];
for (hour of [0,1,2,3,4,5,6,7,8]) {
  show({driver:'codex', used:10+3*Math.min(hour,2)+8*Math.max(0,Math.min(hour,4)-2)+2.5*Math.max(0,hour-4),reset:30});
  heard.push(...(await scan()).coord);
}
if (!logRows().some(r=>r.outcome==='notice-retry')) fail('the usage source is missing but the tick did not report it');
same(heard.map(t=>t.includes('too fast')),[true],'only the warning goes at once');
const queued=JSON.parse(fs.readFileSync(path.join(state,'waiting-coordinator.json')));
same(queued.map(n=>n.text.includes('back in its range')),[true],'the recovery waits');
""")

    def test_an_expected_reset_and_the_part_to_keep_change_the_allowed_pace(self):
        run("expected", r"""
const file = path.join(process.env.XDG_STATE_HOME, 'steward-checks', 'allowances', 'expected.json');
fs.mkdirSync(path.dirname(file), { recursive: true });
fs.writeFileSync(file, JSON.stringify({ codex: { resetsAt: at(20), keep: 10 } }));
show({ driver: 'codex', used: 30, reset: 160 });
await scan();
same([row().allowances[0].range.mayUsePerHour, row().allowances[0].expected.keep], [3, 10], '60 points in 20 hours');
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
show({ driver: 'codex', used: 2, reset: 100 });   // a free reset was used, and T3 still shows the old reset time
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
fs.appendFileSync(watchdogEnv, 'STEWARD_WATCHDOG_ALLOWANCES=0\n');   // the way off in docs/allowance-warning.md
same([(await scan()).texts, row().outcome], [[], 'off'], 'off');
same([(await scan({ allowanceTest: true })).texts, row().outcome], [[], 'off'], 'off also holds the test back');
fs.appendFileSync(watchdogEnv, 'STEWARD_WATCHDOG_ALLOWANCES=1\n');   // and back on
hour = 1;
setSendMode('not coord-thread');
const partial = await scan();
same([row().outcome, partial.texts.length], ['not-sent', 1], 'Main got it, Coordinator failed -> not-sent');
// Even if the Coordinator thread address is replaced AND the next reading is stale/unavailable,
// the retry resolves the new Coordinator address and delivers without duplicating Main.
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
// Partial failure followed by an early reset clears the partial mark, so a later shortage warns both Main and Coordinator.
hour = 4;
show({ driver: 'codex', used: 2, reset: 100 });
await scan();
hour = 5;
show({ driver: 'codex', used: 92, reset: 100 });
setSendMode('not coord-thread-v2');
const partial2 = await scan();
same([row().outcome, partial2.texts.length], ['not-sent', 1], 'second partial send');
hour = 6;
show({ driver: 'codex', used: 2, reset: 100 }); // free reset drops the pending mark
await scan();
hour = 7;
show({ driver: 'codex', used: 94, reset: 100 });
setSendMode('ok');
const bothAgain = await scan();
same([bothAgain.texts.length, bothAgain.coord.length], [1, 2], 'after free reset, both get the new warning, and the Coordinator also that 92 points in an hour is too fast');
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

    def test_only_normal_personal_scan_attempts_a_marked_brief(self):
        run("ready", r"""
const ready = path.join(tmpState, 'steward-checks/allowances/ready');
fs.mkdirSync(ready, { recursive: true });
const attempts = () => logRows().filter(r => r.action === "ready-brief").length;
show({driver: 'codex', used: 25, reset: 100});
await scan();
same(attempts(), 0, "no mark");
fs.writeFileSync(path.join(ready, "AGENT-1"), "{}");
await scan({allowanceTest:true});
same(attempts(), 0, "test warning never launches");
fs.writeFileSync(watchdogEnv, "STEWARD_WATCHDOG_SLOT_WAKE=0\n");
await scan();
same(attempts(), 0, "automatic starts off");
fs.writeFileSync(watchdogEnv, "STEWARD_WATCHDOG_SLOT_WAKE=1\n");
await scan();
same(attempts(), 1, "one attempt per scan");
fs.writeFileSync(path.join(ready, "../dispatch.json"), JSON.stringify({
  starts:[{item:"AGENT-1",id:"",mark:"receipt",run:"interrupted"}]}));
const recovery = (await scan()).coord;
same(recovery.some(s=>["AGENT-1","receipt","interrupted","before retrying"].every(part=>s.includes(part))),true,recovery);
same((await scan()).coord, [], "do not repeat a delivered recovery warning");
""")

    def test_pace_check_tick_delivers_notices_and_acks_only_succeeded_sends(self):
        run("pace-tick", r"""
const tickFile = path.join(tmpRoot, 'pace-tick.json');
const ackFile = path.join(tmpRoot, 'pace-ack.jsonl');
const paceBin = fakeBin('pace-check', `
if [ "$1 $2" = "tick --json" ]; then
  cat '${tickFile}'
  exit 0
fi
if [ "$1" = "ack-notices" ]; then
  cat >> '${ackFile}'
  printf '\\n' >> '${ackFile}'
  exit 0
fi
exit 2
`);
process.env.WATCHDOG_PACE_CHECK_BIN = paceBin;
const paceRows = () => logRows().filter((r) => r.action === 'pace-check');
const acks = () => (fs.existsSync(ackFile) ? fs.readFileSync(ackFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);

show({ driver: 'antigravity', used: 20, reset: 100 });
fs.writeFileSync(tickFile, JSON.stringify({
  released: ['t-1'],
  held: ['t-2'],
  top_only_alerts: ['Pace check: codex is over pace with only top-ranked work running; nothing was held.'],
  top_only_plans: ['codex'],
  room_offers: ['Pace check: 1 chat(s) held on codex; antigravity has room if you want to move a lead.'],
  room_offer_plans: ['codex->antigravity'],
  unranked: [{ thread: 't-unranked', title: 'Unranked task', plan: 'codex' }],
  flush_errors: 0,
}));

// Failed delivery: nothing is acknowledged so the next scan retries.
setSendMode('fail');
const failed = await scan();
same([paceRows().at(-1).outcome, acks().length], ['not-sent', 0], 'failed sends do not ack notices');

// Successful delivery: Coordinator receives all three notices, Main gets none, and ack-notices records all three.
setSendMode('ok');
hour = 1;
const ok = await scan();
same([ok.texts.length, paceRows().at(-1).outcome, acks().length], [0, 'told', 1], 'Main stays silent, Coordinator receives notices, and ack-notices runs once');
same(acks()[0], { unranked: ['t-unranked'], top_only_plans: ['codex'], room_offer_plans: ['codex->antigravity'] }, 'ack-notices carries exact delivered keys');
if (!ok.coord.some((m) => m.includes('pace-check mark t-unranked --rank N'))) fail('unranked notice must include pace-check mark command');
""")

    def test_routine_program_notices_collect_while_urgent_stay_direct(self):
        run("routine-programs", r"""
const sender = path.join(clients, 'notice_delivery.py');
fs.copyFileSync(path.join(repoRoot, 'dot_local/share/agent-harness/workflow_clients/notice_delivery.py'), sender);
fs.copyFileSync(path.join(repoRoot, 'dot_local/share/agent-harness/workflow_clients/notice_usage.py'), path.join(clients, 'notice_usage.py'));
const state = path.join(tmpState, 'agent-ops');
fs.mkdirSync(state, { recursive: true });
fs.writeFileSync(path.join(state, 'notice-minutes'), '20');
const waitingCoord = path.join(state, 'waiting-coordinator.json');
const readWaiting = () => (fs.existsSync(waitingCoord) ? JSON.parse(fs.readFileSync(waitingCoord, 'utf8')) : []);

const tickFile = path.join(tmpRoot, 'pace-tick.json');
const ackFile = path.join(tmpRoot, 'pace-ack.jsonl');
const paceBin = fakeBin('pace-check', `
if [ "$1 $2" = "tick --json" ]; then
  cat '${tickFile}'
  exit 0
fi
if [ "$1" = "ack-notices" ]; then
  cat >> '${ackFile}'
  printf '\\n' >> '${ackFile}'
  exit 0
fi
exit 2
`);
process.env.WATCHDOG_PACE_CHECK_BIN = paceBin;

// 1. Multiple room_offers combine into one queued routine entry; unranked queues; top_only_alerts stays direct.
show({ driver: 'antigravity', used: 20, reset: 100 });
fs.writeFileSync(tickFile, JSON.stringify({
  released: [],
  held: ['t-1', 't-2'],
  top_only_alerts: ['Pace check: claudeAgent is over pace with only top-ranked work running; nothing was held.'],
  top_only_plans: ['claudeAgent'],
  room_offers: [
    'Pace check: 1 chat(s) held on codex; antigravity has room if you want to move a lead.',
    'Pace check: 2 chat(s) held on claudeAgent; antigravity has room if you want to move a lead.',
  ],
  room_offer_plans: ['codex->antigravity', 'claudeAgent->antigravity'],
  unranked: [{ thread: 't-unranked', title: 'Unranked task', plan: 'codex' }],
  flush_errors: 0,
}));
const r1 = await scan();
if (!r1.coord.some((m) => m.includes('only top-ranked work running'))) fail('top_only_alerts must still go direct');
if (r1.coord.some((m) => m.includes('has room if you want to move'))) fail('room_offers must queue, not go direct');
if (r1.coord.some((m) => m.includes('Unranked lead(s)'))) fail('unranked must queue, not go direct');
const q1 = readWaiting();
const roomEntries = q1.filter((e) => e.text.includes('has room if you want to move'));
same(roomEntries.length, 1, 'multiple room_offers combine into one queued entry');
same(roomEntries[0].text.split('\n').length, 1, 'combined room_offers fit on one line');
if (!roomEntries[0].text.includes('codex') || !roomEntries[0].text.includes('claudeAgent')) fail('combined room_offers must carry both lines');
if (!q1.some((e) => e.text.includes('Unranked lead(s)'))) fail('unranked must be queued in waiting-coordinator.json');

// 2. Non-outage watchdog reminders queue, while broken main stays direct.
const scanMod = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
await scanMod.tellCoordinator([], ['Check for a lead or a named wait, oldest first: AGENT-757.']);
const q2 = readWaiting();
if (!q2.some((e) => e.text.includes('Check for a lead or a named wait'))) fail('non-outage reminder must queue');
const beforeDirect = sends().length;
await scanMod.tellCoordinator(['dotfiles: RED on abc123'], []);
same(sends().length, beforeDirect + 1, 'broken main must stay direct');

// 3. 'used too slowly' (side === 'too slow') queues into waiting-coordinator.json instead of going direct.
for (hour of [1, 2, 3, 4, 5, 6, 7]) {
  show({ driver: 'cursor', used: 2 + 0.05 * hour, reset: 100 });
  const slowRes = await scan();
  if (slowRes.coord.some((m) => m.includes('used too slowly'))) fail('used too slowly must queue, not go direct');
}
if (!readWaiting().some((e) => e.text.includes('used too slowly'))) fail('used too slowly must be saved in waiting-coordinator.json');

""")


if __name__ == "__main__":
    unittest.main()
