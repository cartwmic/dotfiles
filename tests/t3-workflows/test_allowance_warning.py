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
  const strip = (s) => s.stdin.replace(/\n\n\[wd-allowance-[^\]]+\](?:\nJob: as .+\nSeat: as \S+)$/, '');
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
    def test_codex_meter_change_reaches_the_allowance_view(self):
        run("codex-view", r"""
for (const [minute, used] of [[0,56], [42,59], [96,60]]) {
  hour = minute / 60;
  show({driver:'codex', used, reset:74});
  await scan();
}
const item = row().allowances[0];
same([item.perHour, item.basisHours], [2.5, 1.6], 'picker still uses 96 minutes');
const view = execFileSync('python3', [path.join(repoRoot, 'dot_local/bin/executable_fleet-view'), '--allowances'], {
  encoding:'utf8', env:{...process.env, FLEET_VIEW_STATE:path.join(tmpState, 'agent-ops'),
    FLEET_VIEW_NOW:at(hour), FLEET_VIEW_LOG:path.join(tmpRoot, 'view.jsonl')}
});
if (!/^  Codex weekly allowance: .*1 point in 54 minutes \(whole points\)/m.test(view) || view.includes('uses 2.50/h')) fail(view);
""")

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
if (!/points in 60 minutes \(whole points\), budget .*min trend: shift .* away/.test(heard[0][2])) fail(heard[0][2]);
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

    def test_catch_up_uses_saved_scan_for_earlier_target_and_first_reading(self):
        run("catch-up", r"""
const file = path.join(process.env.XDG_STATE_HOME, 'steward-checks', 'allowances', 'expected.json');
fs.mkdirSync(path.dirname(file), { recursive: true });
fs.writeFileSync(file, JSON.stringify({ codex: { resetsAt: at(12), keep: 4 } }));
hour = 7.25;
show({driver:'codex', used:74, reset:160});
await scan();
hour = 8;
show({driver:'codex', used:80, reset:160}, {driver:'claudeAgent', used:60, reset:160});
await scan();
const catchUp = () => execFileSync('python3', ['-c', `
import shutil, sys
sys.path.insert(0, "tests/fleet-view")
from test_fleet_view import CatchUp
case = CatchUp()
try:
    case.setUp()
    shutil.copyfile(sys.argv[1], case.state / "workflows.jsonl")
    print(case.view(HOME=case.home(), FLEET_VIEW_NOW=sys.argv[2]))
finally:
    case.doCleanups()
`, path.join(tmpState, 'agent-ops', 'workflows.jsonl'), at(hour)], {cwd:repoRoot, encoding:'utf8'});
const report = catchUp();
same(report.split('\n').some(line=>line.startsWith('| Codex | 20% |') &&
  line.includes('4% by Dec 20 4:00 pm | 8 (45 min) | 4 | Dec 20 2:00 pm |')),true,report);
same(report.split('\n').some(line=>line.startsWith('| Claude | 40% |') &&
  line.includes('too few readings to say')),true,report);
hour = 9;
show({driver:'codex', used:80, reset:160});
await scan();
const steady = catchUp();
same(steady.includes('Above 4% at Dec 20 4:00 pm'), true, steady);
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
const text = ["Codex's weekly allowance has 8% left and resets on Tuesday 22 December at 12:00. Too few readings in the last hour."];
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

    def test_slot_open_wake_fires_on_settled_lead_and_room_return_with_dedupe_and_off_switch(self):
        run("slot-wake", r"""
const dbPath = path.join(tmpRoot, 'slot.sqlite');
process.env.WATCHDOG_T3_DB = dbPath;
const settledThreads = [];
const settledMessages = [];
const addSettled = (tid, iso, seat = 'Lead') => {
  settledThreads.push({ id: tid, payload: { createdBy: 'agent', lineage: { parentThreadId: null }, settledAt: iso } });
  settledMessages.push({ id: `m-${tid}`, thread: tid, role: 'user', at: Date.parse(iso) - 60_000, text: `Seat: ${seat} — task` });
  makeT3Db(dbPath, { threads: settledThreads, messages: settledMessages });
};
makeT3Db(dbPath, { threads: [], messages: [] });
const pickFile = path.join(tmpRoot, 'lead-next.json');
const setPick = (obj) => fs.writeFileSync(pickFile, JSON.stringify(obj));
const leadNextBin = fakeBin('lead-next', `[ "$1" = "--json" ] || exit 2\ncat '${pickFile}'`);
const slotRows = () => logRows().filter((r) => r.action === 'slot-open');
const slotCoordSends = () => sends().filter((s) => s.args.includes(process.env.AGENT_COORDINATOR_THREAD_ID) && s.stdin.includes('[wd-slot-open-'));

// 1. Without WATCHDOG_LEAD_NEXT_BIN present, slot-open wake is a silent no-op.
process.env.WATCHDOG_LEAD_NEXT_BIN = path.join(tmpRoot, 'missing-lead-next');
show({ driver: 'antigravity', used: 40, reset: 100 });
await scan();
same([slotRows().length, slotCoordSends().length], [0, 0], 'no binary -> silent no-op');

// 2. First scan with binary seeds provider weekly headroom polarity (claudeAgent +0.50, antigravity -0.20); no wake on baseline.
process.env.WATCHDOG_LEAD_NEXT_BIN = leadNextBin;
setPick({
  actionId: 'act-1',
  pick: { item: { key: 'AGENT-100', title: 'First' }, model: { name: 'lead', label: 'Opus 5.6 low' } },
  models: [
    { name: 'lead', instanceId: 'claudeAgent', eligible: false, headroomPerHour: 0.50 },
    { name: 'neon', instanceId: 'antigravity', eligible: false, headroomPerHour: -0.20 },
  ],
});
addSettled('mcp:launch:old', new Date(START - 2 * HOUR).toISOString(), 'Lead');
hour = 1;
show({ driver: 'antigravity', used: 41, reset: 100 });
await scan();
same([slotRows().at(-1).outcome, slotRows().at(-1).lead_next_action_id, slotCoordSends().length], ['quiet', 'act-1', 0], 'initial scan records baseline and action_id without waking');

// 3. A settled Reviewer does NOT wake; a newly settled Lead DOES wake once; unchanged next scan stays quiet.
addSettled('mcp:launch:rev-done', new Date(START + 1.05 * HOUR).toISOString(), 'Reviewer');
hour = 1.1;
await scan();
same(slotCoordSends().length, 0, 'settled reviewer does not wake Coordinator');

addSettled('mcp:launch:lead-done', new Date(START + 1.15 * HOUR).toISOString(), 'Lead');
hour = 1.2;
await scan();
same([slotRows().at(-1).outcome, slotRows().at(-1).trigger, slotRows().at(-1).pick_item, slotRows().at(-1).lead_next_action_id, slotCoordSends().length], ['told', 'lead-settled', 'AGENT-100', 'act-1', 1], 'newly settled lead wakes Coordinator once with correlated action_id');
if (!slotCoordSends().at(-1).stdin.includes('Slot open (lead-settled): next ready item is AGENT-100')) fail('wake text names trigger and item');
hour = 1.4;
await scan();
same(slotCoordSends().length, 1, 'unchanged next scan sends nothing');

// 4. Eligibility flip alone (claudeAgent false->true while headroom stays +0.50) and renaming seats across providers stay quiet.
//    antigravity flipping -0.20 -> +0.40 wakes even while eligible stays false (5h low), and a second genuine recovery (-0.30 -> +0.60) wakes again!
setPick({
  actionId: 'act-2',
  pick: { item: { key: 'AGENT-200', title: 'New top item' }, model: { name: 'lead', label: 'Opus 5.6 low' } },
  models: [
    { name: 'opus', instanceId: 'claudeAgent', eligible: true, headroomPerHour: 0.50 },
    { name: 'lead', instanceId: 'antigravity', eligible: false, headroomPerHour: -0.15 },
  ],
});
hour = 2.3;
await scan();
same([slotRows().at(-1).outcome, slotCoordSends().length], ['quiet', 1], 'eligibility flip and seat rename without provider headroom flip send no wake');

setPick({
  actionId: 'act-3',
  pick: { item: { key: 'AGENT-200', title: 'New top item' }, model: { name: 'opus', label: 'Opus 5.6 low' } },
  models: [
    { name: 'opus', instanceId: 'claudeAgent', eligible: true, headroomPerHour: 0.50 },
    { name: 'neon', instanceId: 'antigravity', eligible: false, headroomPerHour: 0.40 },
  ],
});
hour = 3.4;
await scan();
same([slotRows().at(-1).outcome, slotRows().at(-1).trigger, slotCoordSends().length], ['told', 'room-returned:antigravity', 2], 'first provider weekly headroom recovery wakes even while eligible stays false');

setPick({
  actionId: 'act-4',
  pick: { item: { key: 'AGENT-200', title: 'New top item' }, model: { name: 'opus', label: 'Opus 5.6 low' } },
  models: [
    { name: 'opus', instanceId: 'claudeAgent', eligible: true, headroomPerHour: 0.50 },
    { name: 'neon', instanceId: 'antigravity', eligible: false, headroomPerHour: -0.30 },
  ],
});
hour = 4.5;
await scan();
same([slotRows().at(-1).outcome, slotCoordSends().length], ['quiet', 2], 'dip back to negative sends nothing');

setPick({
  actionId: 'act-5',
  pick: { item: { key: 'AGENT-200', title: 'New top item' }, model: { name: 'opus', label: 'Opus 5.6 low' } },
  models: [
    { name: 'opus', instanceId: 'claudeAgent', eligible: true, headroomPerHour: 0.50 },
    { name: 'neon', instanceId: 'antigravity', eligible: true, headroomPerHour: 0.60 },
  ],
});
hour = 5.6;
await scan();
same([slotRows().at(-1).outcome, slotRows().at(-1).trigger, slotCoordSends().length], ['told', 'room-returned:antigravity', 3], 'second genuine weekly headroom recovery wakes again');

// 5. Settlement with waiting items but no eligible model keeps the trigger pending and fires on the next ten-minute scan once a model opens (without waiting for the next hourly scan).
setPick({
  actionId: 'act-6',
  pick: null,
  waiting: [{ key: 'AGENT-300', title: 'Blocked by 5h' }],
  models: [
    { name: 'opus', instanceId: 'claudeAgent', eligible: false, headroomPerHour: -0.40 },
    { name: 'neon', instanceId: 'antigravity', eligible: false, headroomPerHour: 0.60 },
  ],
});
addSettled('mcp:launch:blocked-slot', new Date(START + 5.7 * HOUR).toISOString(), 'Lead');
hour = 5.8;
await scan();
same([slotRows().at(-1).outcome, slotCoordSends().length], ['quiet', 3], 'settlement while no model can start stays quiet and keeps trigger pending');

setPick({
  actionId: 'act-7',
  pick: { item: { key: 'AGENT-300', title: 'Blocked by 5h' }, model: { name: 'neon', label: 'Gemini 4 Neon high' } },
  waiting: [{ key: 'AGENT-300', title: 'Blocked by 5h' }],
  models: [
    { name: 'opus', instanceId: 'claudeAgent', eligible: false, headroomPerHour: -0.40 },
    { name: 'neon', instanceId: 'antigravity', eligible: true, headroomPerHour: 0.60 },
  ],
});
hour = 6.0;
await scan();
same([slotRows().at(-1).outcome, slotRows().at(-1).trigger, slotRows().at(-1).pick_item, slotCoordSends().length], ['told', 'lead-settled', 'AGENT-300', 4], 'ten-minute scan fires the pending settlement wake as soon as a model becomes eligible');

// 6. Failed lead-next still records the shared LEAD_NEXT_ACTION_ID on the unavailable row.
const failBin = fakeBin('lead-next-fail', 'echo "plane down" >&2; exit 1');
process.env.WATCHDOG_LEAD_NEXT_BIN = failBin;
hour = 8.0;
await scan();
same([slotRows().at(-1).outcome, Boolean(slotRows().at(-1).lead_next_action_id), slotCoordSends().length], ['unavailable', true, 4], 'failed lead-next logs correlated lead_next_action_id');
process.env.WATCHDOG_LEAD_NEXT_BIN = leadNextBin;

setPick({ pick: null, wake_id: 'pause-1', wake: 'AGENT-400', wake_model: 'neon', paused: ['AGENT-400'], waiting: [{ key: 'AGENT-300' }],
  models: [{ name: 'neon', instanceId: 'antigravity', eligible: true, headroomPerHour: 0.6 }] });
addSettled('mcp:launch:resume', at(8.01));
hour = 8.04;
await scan();
same([slotRows().at(-1).outcome, slotRows().at(-1).pick_item, slotCoordSends().length], ['told', 'AGENT-400', 5], 'a return wins over the new start');
if (!slotCoordSends().at(-1).stdin.includes('Resume AGENT-400 before starting new work. Room on neon.')) fail('name the resting job');
hour = 8.05;
await scan();
same(slotCoordSends().length, 5, 'do not repeat a return');

addSettled('mcp:launch:same-pause', at(8.051));
hour = 8.06;
await scan();
same(slotCoordSends().length, 5, 'same pause stays quiet through another settlement');
setPick({ pick: null, wake_id: 'pause-2', wake: 'AGENT-400', wake_model: null, paused: ['AGENT-400'] });
addSettled('mcp:launch:later-pause', at(8.07));
hour = 8.08;
await scan();
if (!slotCoordSends().at(-1).stdin.includes('choose the account manually')) fail('no automatic replacement');
same(slotCoordSends().length, 6, 'a later pause of the same job needs a fresh notice');

// 7. STEWARD_WATCHDOG_SLOT_WAKE=0 suppresses wakes on the next scan.
fs.writeFileSync(watchdogEnv, 'STEWARD_WATCHDOG_SLOT_WAKE=0\n');
addSettled('mcp:launch:while-off', new Date(START + 8.05 * HOUR).toISOString(), 'Lead');
hour = 8.1;
await scan();
same([slotRows().at(-1).outcome, slotCoordSends().length], ['off', 6], 'off switch suppresses slot-open wake');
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
if (!ok.coord.some((m) => m.includes('t-unranked') && m.includes('give it a job on the board'))) fail('unranked notice must say what gives the chat its place');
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

// 4. Slot-open ('a place is free') queues via --replace slot-open so only the newest state is kept.
const pickFile = path.join(tmpRoot, 'slot-pick.json');
process.env.WATCHDOG_LEAD_NEXT_BIN = fakeBin('lead-next', `cat '${pickFile}'`);
fs.writeFileSync(pickFile, JSON.stringify({ actionId: 's1', pick: null, wake_id: 'w1', wake: 'AGENT-684', wake_model: 'lead', paused: ['AGENT-684'], models: [{ name: 'opus', instanceId: 'claudeAgent', eligible: true, headroomPerHour: 0.5 }] }));
hour = 8;
await scan();
fs.writeFileSync(pickFile, JSON.stringify({ actionId: 's2', pick: null, wake_id: 'w2', wake: 'AGENT-684', wake_model: 'google-opus', paused: ['AGENT-684'], models: [{ name: 'opus', instanceId: 'claudeAgent', eligible: true, headroomPerHour: 0.5 }] }));
hour = 9;
await scan();
const slotQueued = readWaiting().filter((e) => e.replace_key === 'slot-open');
same(slotQueued.length, 1, 'only the newest slot-open entry is kept in waiting-coordinator.json');
if (!slotQueued[0].text.includes('Room on google-opus')) fail(`expected newest slot-open text, got: ${slotQueued[0].text}`);
""")


if __name__ == "__main__":
    unittest.main()
