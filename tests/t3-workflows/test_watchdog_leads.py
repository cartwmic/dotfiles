"""A lead that stops without an alarm is reminded once, then the Coordinator gets one line. Every test runs the whole watchdog on a made-up T3 store; its clock is WATCHDOG_NOW, so nothing waits."""
import unittest

from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness


SETUP = WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
// Only the watchdog itself is approved, so no other schedule is missed when the clock moves on.
const own = new RegExp(`^  ${WD}:\\n(?:    .*\\n)+`, 'm').exec(fs.readFileSync(approvalsPath, 'utf8'))[0];
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), 'version: 1\nschedules:\n' + own);
const T0 = Date.now(), MIN = 60_000;
const at = (m) => new Date(T0 + m * MIN).toISOString();
const LEAD = 'Seat: Lead (model x). Do the work.';
// chats: id -> {turns: [text or [text, 'running']], payload, sender}. The made-up store lets every ended run end one minute before the test, so the scans before 0 see nothing stop, and the clock moves on after it.
let chats = {}, more = {}, lost = false;
const lead = (over = {}) => ({turns: [LEAD], ...over});
const store = () => {
  const rows = {threads: [], runs: [], ...more, messages: [...(more.messages ?? [])]};
  for (const [id, {turns, payload, sender, ago}] of Object.entries(chats)) {
    rows.threads.push({id, title: `Title ${id}`, payload, ago});
    turns.map((turn) => [turn].flat()).forEach(([text, status = 'completed'], i) => {
      rows.messages.push({id: `${id}-m${i}`, thread: id, role: 'user', at: T0 - 5 * MIN + i, text, extra: {senderThreadId: sender}});
      rows.runs.push({id: `${id}-r${i}`, thread: id, ordinal: i + 1, status, done: status === 'completed'});
    });
  }
  makeT3Db(t3DbFile, rows);
  if (lost) execFileSync('sqlite3', ['-bail', t3DbFile, 'DROP TABLE workflow_runs;']); // a T3 that stores its workflow runs elsewhere
};
// The messages of the scan at minute `m`, as [thread, text].
const look = async (m) => {
  store();
  process.env.WATCHDOG_NOW = String(T0 + m * MIN);
  const before = sends().length;
  await runAsync(WD, {});
  return sends().slice(before).map((s) => [s.args[2], s.stdin]);
};
const who = async (m) => (await look(m)).map(([thread]) => thread);
const begin = async () => same(await who(-10), [], 'the first scan');
const paceBin = path.join(tmpRoot, 'pace-check');
const setHeld = (ids) => fs.writeFileSync(paceBin, `#!/bin/sh\necho '${JSON.stringify({held: ids.map(thread => ({thread}))})}'\n`, {mode: 0o755});
process.env.WATCHDOG_PACE_CHECK_BIN = paceBin;
const leadRows = () => wdRows().filter((r) => r.action === 'watchdog-lead').map((r) => [r.outcome, r.threadId, r.minutes >= 45]);
"""


def scenario(name, body):
    run_harness(name, SETUP + body + WATCHDOG_END)


class Examples(unittest.TestCase):
    def test_expiry_and_assignment_are_rechecked_without_a_board_edit(self):
        scenario("unclaimed-fields", r"""
const {unclaimedRequests} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const row = (key, handoff = '', request = true) => ({key, handoff, request, created_at: at(Number(key.split("-")[1] || 0))});
same(unclaimedRequests([row('AGENT-8', 'Given to: mcp:active.')], [{thread_id:'mcp:active', title:'lead'}], [], T0), [], 'sentence punctuation');
const board = [row('AGENT-9'), row('AGENT-1', 'Given to: one for group A'), row('AGENT-2', 'Waits for: build, until ' + at(5)),
  row('AGENT-3', 'Waits for: '), row('AGENT-4', '', false), row('AGENT-5'), row('AGENT-6'), row('AGENT-7', 'Given to: closed')];
const cards = [{kind: 'card', item: 'Plane: agent-5-alerts'}, {kind: 'gate', folded_cards: [{item: 'AGENT-6'}]}];
same(unclaimedRequests(board, [{thread_id:'one', title:'AGENT-90'}], cards, T0), ['AGENT-3','AGENT-7','AGENT-9'], 'only uncovered requests, oldest first');
same(unclaimedRequests(board, [], [], T0 + 5*MIN), ['AGENT-1','AGENT-2','AGENT-3','AGENT-5','AGENT-6','AGENT-7','AGENT-9'], 'lead, date and cards ended');
const linked = (from, to) => row(from, 'Waits for: build, until ' + to);
same(unclaimedRequests([linked('AGENT-8', at(-5)), linked('AGENT-7','card closed'), linked('AGENT-6','missing')],
  [{thread_id:'two',title:'(AGENT-8, 7, 6)'}], [], T0), [], 'active again after a wait');
const chain = [linked('A','B'), linked('B','C'), row('C','Waits for: approval, until ' + at(10))];
same(unclaimedRequests(chain, [], [], T0), [], 'a dated wait at the end of a chain');
same(unclaimedRequests(chain.slice(0,2), [], [], T0), ['A','B'], 'finished job releases its dependants');
same(unclaimedRequests([...chain.slice(0,2),linked('C','A')], [], [], T0), ['A','B','C'], 'circular wait');
same(unclaimedRequests([linked('A','card open')], [], [{kind:'card',runId:'open'}], T0), [], 'named card');
const reasons = {};
unclaimedRequests([linked('AGENT-7','card open'),row('AGENT-8')], [{thread_id:'running',title:'AGENT-8'}],
  [{kind:'card',runId:'open',item:'AGENT-7'}], T0, reasons);
same(reasons, {'AGENT-7':'open card: open','AGENT-8':'lead title: running'}, 'specific coverage sources');
same(unclaimedRequests([linked('A','card open')], [], [], T0), ['A'], 'answered card');
""")

    def test_board_assignment_covers_a_prefaced_lead_and_reminds_it_until_settled(self):
        scenario("prefaced-lead", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const board = [
  {key:'AGENT-41',lead:'assigned',handoff:'Given to: assigned'},
  {key:'AGENT-42',lead:'assigned',handoff:'Waits for: delivery, until '+at(30)},
  {key:'AGENT-43',handoff:'Waits for: delivery, until AGENT-42'}
].map(row=>({...row, request:true, created_at:at(-100), updated_at:at(0)}));
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
const turns = ['Please pick this up.\n'+LEAD];
chats = {assigned: lead({turns}), unrelated: lead({turns})};
same(await who(0), [], 'open assignment without a seat prefix');
same(await who(60), ['assigned'], 'one reminder, no abandonment');
const log = wdRows().filter(r=>r.action==='watchdog-requests').at(-1);
same(log.covered['AGENT-41'], 'Given to: assigned', 'assignment source');
same(log.covered['AGENT-43'], board[2].handoff, 'wait source');
chats.assigned.payload = {settledAt: at(61)};
const sent = await look(120);
same(sent.map(([id,text])=>[id,text.match(/AGENT-\d+/g)]), [['coord-thread',['AGENT-41','AGENT-42','AGENT-43']]], 'settled lead no longer covers the chain');
""")

    def test_assignments_to_main_and_coordinator_do_not_count_as_leads(self):
        scenario("assigned-nonleads", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const main = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts').MAIN_THREAD_ID;
const board = [
  {key:'AGENT-41',lead:main,handoff:'Given to: '+main},
  {key:'AGENT-42',lead:'coord-thread',handoff:'Waits for: delivery, until '+at(30)}
].map(row=>({...row, request:true, created_at:at(-100), updated_at:at(0)}));
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
chats = {[main]: {turns:['Hello'],payload:{pinnedAt:at(-20)}}, 'coord-thread': {turns:['Seat: Coordinator']}};
const notices = async m => (await look(m)).map(([id,text])=>[id,text.match(/AGENT-\d+/g)]);
same(await notices(0), [['coord-thread',['AGENT-41']]], 'only the dated wait covers work');
same(await notices(60), [['coord-thread',['AGENT-42']]], 'wait expired, no lead reminder');
""")

    def test_pinned_lead_covers_work_only_while_active(self):
        scenario("pinned-active", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const board = [
  {key:'AGENT-41',lead:'assigned',handoff:'Given to: assigned'},
  {key:'AGENT-42',handoff:'Waits for: delivery, until AGENT-41'},
  {key:'AGENT-43',handoff:''}
].map(row=>({...row, request:true, created_at:at(-100), updated_at:at(0)}));
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
const payload = {pinnedAt:at(-1)};
chats = {assigned: lead({turns:[['You lead this job.', 'running']],payload}),
         'AGENT-43': lead({turns:[[LEAD,'running']],payload})};
same(await who(0), [], 'running pinned leads cover assignment, dependent and title');
chats.assigned.turns = ['You lead this job.'];
chats['AGENT-43'].turns = [LEAD];
same((await look(60)).map(([id,text])=>[id,text.match(/AGENT-\d+/g)]),
     [['coord-thread',['AGENT-41','AGENT-42','AGENT-43']]], 'idle pinned leads get no reminders and cover nothing');
""")

    def test_unclaimed_backlog_returns_after_a_lead_settles(self):
        scenario("unclaimed-backlog", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const board = ['Backlog','In Progress','Todo'].map((state,i) => ({
  key: 'AGENT-' + (41+i), state, request:true, lead: i===2 ? 'assigned' : '', handoff: i===2 ? 'Given to: assigned' : '', created_at:at(-100-i), updated_at:at(0)
}));
standIn('plane-item', `test "$*" = "list AGENT --handoffs" || exit 1
echo '${JSON.stringify(board)}'`);
const running = lead({turns: [[LEAD, 'running']]});
chats = {'AGENT-41': running, 'AGENT-42': running, assigned: running};
const alerts = async m => (await look(m)).map(([who,text]) => { const [said, job] = text.split('\nJob: '); if (!said.includes('Check for a lead or a named wait') && !/^as \S+ at \S+Z\nSeat: as \S+$/.test(job)) throw Error('no job: ' + text); return [who, said]; }).filter(([,text]) => text.includes('AGENT-')).map(([who,text]) => {
  if (!text.includes('Waits for: count: WHAT, until YYYY-MM-DD')) throw Error(text);
  return [who,text.match(/AGENT-\d+/g)];
});
same(await alerts(0), [], 'leads running');
const pin = lead({payload: {pinnedAt: at(1)}});
chats = {'AGENT-41': lead({payload: {settledAt: at(1)}}), 'AGENT-42': pin, assigned: pin};
const notice = [['coord-thread',['AGENT-43','AGENT-42','AGENT-41']]];
same(await alerts(10), notice, 'settled and pinned leads, all states, oldest first');
same(wdRows().filter(r=>r.action==='watchdog-scan').at(-1).outcome, 'candidates', 'request counted');
same(await alerts(20), [], 'one notice');
chats = {'AGENT-41': running, 'AGENT-42': running, assigned: running};
same(await alerts(30), [], 'taken again');
chats = {'AGENT-41': lead()};
same(await alerts(40), notice, 'lost again');
board[0].updated_at = at(45);
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
same(await alerts(50), [], 'metadata edit');
board[0].words = 'new request';
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
same(await alerts(60), [['coord-thread',['AGENT-41']]], 'new words on an already reported item');
same(await alerts(70), [], 'new words reported once');
""")

    def test_a_lead_waiting_for_an_install_is_not_reminded_and_resumes_when_installed(self):
        """Example 1 end to end: real dotfiles-apply registers the wait, watchdog stays quiet while it waits, install wakes the lead so it resumes its next turn, and a later idle stop is reminded."""
        scenario("lead-install-wake", r"""
await begin();
chats = {one: lead()};
const repoRoot = process.cwd();
const applyBin = path.join(repoRoot, 'dot_local/bin/executable_dotfiles-apply');
const work = fs.mkdtempSync(path.join(scratchHome, 'install-journey-'));
const bare = path.join(work, 'remote.git'), author = path.join(work, 'author'), src = path.join(work, 'src'), home = path.join(work, 'home'), bin = path.join(work, 'bin');
fs.mkdirSync(home); fs.mkdirSync(bin);
const gitEnv = {...process.env, GIT_AUTHOR_NAME: 'test', GIT_AUTHOR_EMAIL: 'test@localhost', GIT_COMMITTER_NAME: 'test', GIT_COMMITTER_EMAIL: 'test@localhost'};
execFileSync('git', ['init', '-q', '--bare', '-b', 'main', bare], {env: gitEnv});
execFileSync('git', ['clone', '-q', bare, author], {env: gitEnv});
fs.writeFileSync(path.join(author, 'dot_a'), 'one\n');
execFileSync('git', ['-C', author, 'add', '-A'], {env: gitEnv});
execFileSync('git', ['-C', author, 'commit', '-qm', 'init'], {env: gitEnv});
execFileSync('git', ['-C', author, 'push', '-q', 'origin', 'HEAD:main'], {env: gitEnv});
execFileSync('git', ['clone', '-q', bare, src], {env: gitEnv});
fs.writeFileSync(path.join(author, 'dot_a'), 'two\n');
execFileSync('git', ['-C', author, 'add', '-A'], {env: gitEnv});
execFileSync('git', ['-C', author, 'commit', '-qm', 'change'], {env: gitEnv});
execFileSync('git', ['-C', author, 'push', '-q', 'origin', 'HEAD:main'], {env: gitEnv});
const change = execFileSync('git', ['-C', author, 'rev-parse', 'HEAD'], {encoding: 'utf8'}).trim();
const cfg = path.join(work, 'chezmoi.yaml');
fs.writeFileSync(cfg, `sourceDir: ${src}\ndata:\n  profile: personal\n`);
fs.writeFileSync(path.join(bin, 'ci-main-status'), `#!/bin/sh\necho "dotfiles: GREEN  run 1 passed on ${change.slice(0, 7)}, which contains ${change.slice(0, 7)}; commit ${change}"\n`, {mode: 0o755});
const wakeFile = path.join(work, 'wakes.jsonl');
fs.writeFileSync(path.join(bin, 't3'), `#!/usr/bin/env python3\nimport json, sys\nopen(${JSON.stringify(wakeFile)}, 'a').write(json.dumps({'thread': sys.argv[3], 'text': sys.stdin.read()}) + '\\n')\n`, {mode: 0o755});
const stateHome = path.resolve(opsDir, '..');
const applyEnv = {...process.env, HOME: home, PATH: `${bin}:${process.env.PATH}`, XDG_STATE_HOME: stateHome, DOTFILES_APPLY_CHEZMOI_ARGS: `--config ${cfg} --config-format yaml --source ${src} --destination ${home}`};
execFileSync('chezmoi', ['--no-tty', '--config', cfg, '--config-format', 'yaml', '--source', src, '--destination', home, 'apply'], {env: applyEnv});
// Lead `one` registers its install alarm and stops. Point the watchdog's retry binary at the same scratch env.
const retryWrap = path.join(work, 'retry-apply');
fs.writeFileSync(retryWrap, `#!/bin/sh\nHOME=${JSON.stringify(home)} PATH=${JSON.stringify(applyEnv.PATH)} DOTFILES_APPLY_CHEZMOI_ARGS=${JSON.stringify(applyEnv.DOTFILES_APPLY_CHEZMOI_ARGS)} exec python3 ${JSON.stringify(applyBin)} "$@"\n`, {mode: 0o755});
process.env.WATCHDOG_DOTFILES_APPLY_BIN = retryWrap;
execFileSync('python3', [applyBin, '--wake-when-installed', change], {env: {...applyEnv, T3CODE_THREAD_ID: 'one'}});
// Watchdog stays silent at 30 min and 300 min while the install alarm is open (and nothing wakes early).
same(await who(30), [], '30 minutes later, waiting for install');
same(fs.existsSync(wakeFile), false, 'not woken before install');
same(await who(300), [], '5 hours later, still waiting for install');
// The change is installed -> dotfiles-apply wakes `one` directly and clears the waiter.
execFileSync('python3', [applyBin, '--contains', change, '.a'], {env: applyEnv});
const woken = fs.readFileSync(wakeFile, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
same([woken.length, woken[0].thread, woken[0].text.includes(`${change.slice(0, 12)}`) && woken[0].text.includes('are installed here')], [1, 'one', true], 'install woke lead one');
// The wake starts `one`'s next turn (running -> completed) and `one` goes on by itself.
chats.one.turns.push([woken[0].text, 'running']);
same(await who(305), [], 'running its resumed turn');
chats.one.turns[chats.one.turns.length - 1] = [woken[0].text, 'completed'];
// If `one` later stops without setting a new alarm, watchdog reminds it once 45 minutes have passed.
same(await who(310), ['one'], 'no longer waiting once installed and stopped again');
""")

    def test_watchdog_retries_open_install_waiter_and_skips_when_empty(self):
        scenario("lead-install-retry", r"""
await begin();
chats = {one: lead()};
const stateHome = path.resolve(opsDir, '..');
const waitersDir = path.join(stateHome, 'dotfiles-apply', 'waiters');
fs.mkdirSync(waitersDir, {recursive: true});
const waiterFile = path.join(waitersDir, 'w1.json');
const callsFile = path.join(scratchHome, 'deliver-calls.log');
const stub = path.join(scratchHome, 'fake-dotfiles-apply');
fs.writeFileSync(stub, `#!/bin/sh\necho "$*|$XDG_STATE_HOME" >> ${JSON.stringify(callsFile)}\nrm -f ${JSON.stringify(waiterFile)}\n`, {mode: 0o755});
process.env.WATCHDOG_DOTFILES_APPLY_BIN = stub;
fs.writeFileSync(waiterFile, JSON.stringify({thread: 'one', asked: '#12', commit: 'a'.repeat(40), created_at: '2026-12-25T00:00:00Z'}));
same(await who(300), [], 'lead with open waiter is not reminded while delivery checks');
const deliverCalls = fs.readFileSync(callsFile, 'utf8').trim().split('\n');
same(deliverCalls, [`--deliver-wakes|${stateHome}`], 'watchdog called --deliver-wakes once');
same(await who(310), ['one'], 'waiter cleared and lead reminded if still idle without new alarm');
same(fs.readFileSync(callsFile, 'utf8').trim().split('\n').length, 1, 'no second --deliver-wakes call');
""")

    def test_a_lead_with_a_job_that_will_wake_it_is_left_alone_until_the_job_ends(self):
        scenario("lead-job", r"""
await begin();
chats = {one: lead()};
const jobs = path.join(opsDir, '../run-and-wake/log.jsonl');
fs.mkdirSync(path.dirname(jobs), {recursive: true});
const start = {job: 'j1', event: 'start', thread: 'one', pid: process.pid};
writeJsonl(jobs, [start]);
same(await who(300), [], 'the job runs');
if (process.platform === 'linux') {
  const stat = fs.readFileSync('/proc/self/stat', 'utf8');
  const pid_start = stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19];
  writeJsonl(jobs, [{...start, pid_start, boot: fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim()}]);
  same(await who(305), [], 'the recorded process still runs');
}
writeJsonl(jobs, [{...start, thread: 'another'}]);
same(await who(310), ['one'], 'a job of another thread');
chats = {two: lead()};
writeJsonl(jobs, [{...start, thread: 'two'}, {job: 'j1', event: 'end', exit: 0}]);
same(await who(320), ['two'], 'the job has ended');
chats = {three: lead()};
writeJsonl(jobs, [{...start, thread: 'three', pid: 2 ** 22 + 1}]);
same(await who(330), ['three'], 'its process is gone, and no end was written');
""")

    def test_invalid_and_reused_job_pids_do_not_silence_the_reminder(self):
        scenario("lead-job-identity", r"""
await begin();
const jobs = path.join(opsDir, '../run-and-wake/log.jsonl');
fs.mkdirSync(path.dirname(jobs), {recursive: true});
const cases = [{pid: 0}, {pid: null}, {}, {pid: -1}, {pid: process.pid, pid_start: 'old'}];
if (process.platform === 'linux') cases.push({pid: process.pid, boot: 'earlier-boot'});
chats = Object.fromEntries(cases.map((_, i) => ['lead' + i, lead()]));
writeJsonl(jobs, cases.map((fields, i) => ({job: 'job' + i, event: 'start', thread: 'lead' + i, ...fields})));
same((await who(300)).sort(), Object.keys(chats), 'invalid or reused process ids');
""")

    def test_a_lead_with_a_timer_for_its_report_is_not_reminded(self):
        scenario("lead-timer", r"""
await begin();
chats = {one: lead()};
more = {tasks: [{thread: 'one'}]};
same(await who(300), [], 'the timer is set');
more = {tasks: [{thread: 'one', enabled: false}]};
same(await who(310), ['one'], 'the timer has fired and is off');
""")

    def test_a_lead_that_sets_an_alarm_after_the_reminder_is_all_the_coordinator_never_hears_of(self):
        scenario("lead-reminded", r"""
await begin();
chats = {one: lead()};
same(await who(40), [], '41 minutes after the stop');
const [[thread, text], ...others] = await look(50);
same([thread, others], ['one', []], '51 minutes after the stop');
if (!/nothing will wake you.*set an alarm.*settle this thread/s.test(text)) fail(text);
same(leadRows(), [['reminded', 'one', true]], 'its row');
chats.one.turns.push(text);
more = {tasks: [{thread: 'one'}]};
for (const m of [60, 100, 400]) same(await who(m), [], `with its alarm, at ${m}`);
""")

    def test_a_lead_that_sets_none_gives_the_coordinator_one_line_until_a_new_message(self):
        scenario("lead-told", r"""
await begin();
chats = {one: lead(), two: lead()};
const reminders = await look(50);
same(reminders.map(([t]) => t), ['one', 'two'], 'one reminder each');
for (const [t, text] of reminders) chats[t].turns.push(text);
same(await who(94), [], '44 minutes after the reminder');
const [[thread, text], ...others] = await look(95);
same([thread, others, text.match(/lead (one|two) "Title/g)], ['coord-thread', [], ['lead one "Title', 'lead two "Title']], 'one message, one line for each');
same(leadRows().slice(2), [['told-coordinator', 'one', true], ['told-coordinator', 'two', true]], 'their rows');
for (const m of [105, 200, 2000]) same(await who(m), [], `silence at ${m}`);
chats.one.turns.push('Go on.');
same(await who(2010), ['one'], 'a new message starts afresh');
""")

    def test_idle_compaction_does_not_delay_or_restart_lead_reminder(self):
        scenario("lead-idle-compaction", r"""
await begin();
const makeCompactDb = (compactAt, extraTurns = []) => {
  const rows = {threads: [{id: 'one', title: 'Title one'}], runs: [{id: 'r0', thread: 'one', ordinal: 1, status: 'completed', done: true}], messages: []};
  rows.messages.push({id: 'm0', thread: 'one', role: 'user', at: T0 - 5 * MIN, text: LEAD});
  extraTurns.forEach(([text, m], i) => {
    rows.messages.push({id: `mx${i}`, thread: 'one', role: 'user', at: T0 + m * MIN, text});
  });
  if (compactAt !== null) {
    rows.messages.push({id: 'mc', thread: 'one', role: 'user', at: T0 + compactAt * MIN, text: '/compact', extra: {idleCompaction: 'beforeCacheExpires'}});
  }
  makeT3Db(t3DbFile, rows);
};
const scanAt = async (m) => {
  process.env.WATCHDOG_NOW = String(T0 + m * MIN);
  const before = sends().length;
  await runAsync(WD, {});
  return sends().slice(before).map((s) => [s.args[2], s.stdin]);
};
makeCompactDb(40);
same((await scanAt(43)).map(([t]) => t), [], '44 min after real end');
const rem = await scanAt(45);
same(rem.map(([t]) => t), ['one'], 'compaction at 40 min did not delay reminder at 45 min');
makeCompactDb(null, [[rem[0][1], 45]]);
const escalated = await scanAt(95);
same(escalated.map(([t]) => t), ['coord-thread'], 'coordinator told once');
makeCompactDb(150, [[rem[0][1], 45]]);
for (const m of [200, 300, 500]) same((await scanAt(m)).map(([t]) => t), [], `no restart after compaction at ${m}`);
""")

    def test_the_row_that_the_coordinator_was_told_is_written_only_when_the_line_arrived(self):
        scenario("lead-unsent", r"""
await begin();
chats = {one: lead()};
const [[, text]] = await look(50);
chats.one.turns.push(text);
setSendMode('fail');
for (const m of [95, 105]) same([await who(m), leadRows().length], [['coord-thread'], 1], `tried at ${m}, and no row`);
setSendMode('ok');
same(await who(115), ['coord-thread'], 'it arrives');
same(leadRows().slice(1), [['told-coordinator', 'one', true]], 'one row');
same([await who(125), leadRows().length], [[], 2], 'and that was all');
""")

    def test_a_lead_that_closed_its_chat_is_told_to_nobody(self):
        scenario("lead-settled", r"""
await begin();
chats = {one: lead({payload: {settledAt: at(5)}}), open: lead()};
same(await who(300), ['open'], 'only the open one');
process.env.STEWARD_WATCHDOG_REQUESTS = '0';
chats.open.payload = {settledAt: at(301)};
same(await who(360), [], 'settled after reminder');
same(JSON.parse(fs.readFileSync(path.join(opsDir,'watchdog-alerted.json'),'utf8')).leads, {}, 'forget closed leads even when board checks are off');
""")


class Who(unittest.TestCase):
    def test_nobody_else_is_ever_reminded(self):
        scenario("lead-others", r"""
await begin();
const first = (text) => ({turns: [text]});
chats = {
  owner: first('Can you look at this?'), quotes: first('What does "Seat: Lead" mean?'), builder: first('Seat: Builder (model x). Build.'), coordinator: first('Seat: Coordinator'),
  helper: lead({payload: {lineage: {relationshipToParent: 'subagent'}}}), moved: lead({payload: {handoff: {state: 'departed'}}}),
  pinned: lead({payload: {pinnedAt: at(1)}}), snoozed: lead({payload: {snoozedUntil: at(5000)}}), working: lead({turns: [LEAD, ['Go on.', 'running']]}), held: lead(),
  woken: lead({payload: {snoozedUntil: at(100)}}), small: first('Seat: lead'), comma: first('Seat: Lead, model x'), bare: first('SEAT: LEAD\nGo.'),
};
const note = path.join(scratchHome, '.local/share/coordinator-workspace/STATE.md');
fs.mkdirSync(path.dirname(note), {recursive: true});
fs.writeFileSync(note, '- **Owner-held:** `held`\n');
// `working` is silent for hours by the clock of the store, which is another check's business.
process.env.STEWARD_WATCHDOG_THREADS = '0';
same((await who(300)).sort(), ['bare', 'comma', 'small', 'woken'], 'the leads with nothing to wake them, however the first line is written');
fs.rmSync(note);
same(await who(310), ['held'], 'no longer held');
""")

    def test_a_lead_that_stopped_before_the_first_scan_is_reminded_too(self):
        scenario("lead-first-scan", r"""
fs.mkdirSync(opsDir, {recursive: true});
const file = path.join(opsDir, 'watchdog-alerted.json');
fs.writeFileSync(file, JSON.stringify({quiet: {old: {key: 'm|60', msgId: 'm', verdict: 'handoff'}}, quietTries: {old: {key: 'm|60', msgId: 'm', n: 1, attempts: 1, retryAfter: 1}}}));
chats = {old: lead()};
const [[to, text], ...rest] = await look(300);
same(rest, [], 'one reminder and nobody else');
same([to, ...text.split('\n').slice(-2)], ['old', 'Job: as old at ' + at(-5), 'Seat: as old'], 'the first scan, hours after the stop: the job of its last message, not of the scan');
same(Object.keys(JSON.parse(fs.readFileSync(file, 'utf8'))).filter((k) => k.startsWith('quiet')), [], 'what the old check saved is dropped');
""")


class Alarms(unittest.TestCase):
    def test_held_leads_get_no_reminder_while_prose_still_wakes(self):
        scenario("paused-replay", r"""
await begin();
const note = path.join(scratchHome, '.local/share/coordinator-workspace/STATE.md');
fs.mkdirSync(path.dirname(note), {recursive:true});
fs.writeFileSync(note, '- Held: `held`\n');
const pr = {number:17,repository:'org/project',host:'github.com',snapshot:{state:'open',checksState:'passing'},watch:{startedAt:at(-60),headSha:'a',checksPending:false,passedChecks:['build']}};
chats = Object.fromEntries(['prose','held','active'].map(id=>[id,lead({payload:{pullRequests:[pr]}})]));
more = {
  messages: [{id:'prose-answer',thread:'prose',role:'assistant',at:T0-2*MIN,text:'Paused until the checks on #17 finish.'}],
  watchEvents: Object.keys(chats).flatMap(thread=>[{thread,time:at(2),link:{...pr,watch:{...pr.watch,checksPending:true}}},{thread,time:at(3),link:pr}])
};
const first = await who(10);
const {remindLeads, watchdogPaths} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const stale = [{threadId:'held',stop:at(-5),minutes:10,repeat:"17:6"}];
same(await remindLeads(T0+10*MIN,stale,watchdogPaths(note)),0,'replaying an older scan respects current holds');
same(first.sort(),['active','prose'],'explicit hold blocks reminder; reply wording does not');
const later = await look(1500);
same(later.map(([id])=>id),['coord-thread'],'only the Coordinator checks a stale hold');
same(later[0][1].includes('lead held '),true,'review held');
same(await who(1505),[],'one escalation per stop');
fs.writeFileSync(note, '');
same(await who(1510), ['held'], 'removing the explicit hold lets the lead wake');
""")

    def test_repeated_pass_wakes_once_despite_an_unrelated_card(self):
        scenario("repeat-pass", r"""
await begin();
const link = (checksPending, headSha = 'a', passedChecks = ['build']) => ({
  number: 17, repository: 'org/project', host: 'github.com',
  snapshot: {state: 'open', checksState: checksPending ? 'pending' : 'passing'},
  watch: {startedAt: at(-45), until: 'merged', checksPending, headSha, passedChecks}
});
const watching = pr => lead({payload: {pullRequests: [pr]}});
chats = {repeat: watching(link(false)), push: watching(link(false, 'b')), first: watching(link(false)), pending: watching(link(true))};
more = {
  workflowRuns: Object.keys(chats).map(replyThreadId => ({input: {replyThreadId}})),
  watchEvents: Object.keys(chats).flatMap(thread => [
    {thread, time: at(2), link: link(true, 'a', thread === 'first' ? [] : ['build'])},
    {thread, time: at(8), link: chats[thread].payload.pullRequests[0]}
  ])
};
const sent = await look(10);
same(sent.map(([id]) => id), ['repeat'], 'first scan after a repeated pass');
same(sent[0][1].includes('#17'), true, 'name the finished repeat');
same(await who(20), [], 'same completion is not sent twice');
const escalated = await look(60);
same(escalated.map(([id]) => id), ['coord-thread'], 'if repeat reminder starts no turn, Coordinator hears after deadline');
""")

    def test_repeat_identity_and_turn_order(self):
        scenario("repeat-order", r"""
await begin();
const link = (state, number=17, passed=['build']) => ({
  number, repository:'org/repo', host:'github.com', snapshot:{state:'open',checksState:state},
  watch:{startedAt:at(-30),headSha:'a',checksPending:state==='pending',passedChecks:passed}
});
const event = (thread,time,value) => ({thread,time:at(time),link:value});
const turn = (thread,time,status) => ({...event(thread,time,status?{status}:{}),type:'run.updated'});
const watching = (...links) => lead({payload:{pullRequests:links}});
chats = {early:watching(link('passing')), failed:watching(link('failing')), native:watching(link('passing')),
         push:watching(link('passing')), gap:watching(link('passing')), split:watching(link('passing')),
         midturn:watching(link('passing')), twice:watching(link('passing'),link('passing',18)),
         reverse:watching(link('passing',17),link('passing',18))};
more = {workflowRuns:Object.keys(chats).map(replyThreadId=>({input:{replyThreadId}})),watchEvents:[]};
for (const [id,chat] of Object.entries(chats)) {
  if (id==='reverse') {
    const [pr17, pr18] = chat.payload.pullRequests;
    more.watchEvents.push(event(id,-2,link('pending',17,['build'])), event(id,-2,link('pending',18,['build'])));
    more.watchEvents.push(event(id,2,pr18), event(id,4,pr17));
    continue;
  }
  for (const pr of chat.payload.pullRequests) {
    if (id==='midturn') more.watchEvents.push(turn(id,-3,'running'));
    more.watchEvents.push(event(id,-2,link('pending',pr.number,id==='push'?[]:['build'])));
    if (id==='early') more.watchEvents.push(turn(id,-1));
    if (id==='gap') more.watchEvents.push(event(id,1,{...pr,watch:{startedAt:at(-30),headSha:'a',passedChecks:['build']}}));
    if (id==='split') more.watchEvents.push(event(id,1,{...pr,snapshot:{state:'open',checksState:'pending'},watch:{startedAt:at(-30),headSha:'a',checksPending:false,passedChecks:['build']}}));
    more.watchEvents.push(event(id,2,pr));
    if (id==='midturn') more.watchEvents.push(turn(id,3,'completed'));
    if (id==='native'||id==='push') more.watchEvents.push(turn(id,3));
  }
}
const got = await look(10);
same(got.map(([id])=>id).sort(),['early','failed','gap','midturn','reverse','split','twice'],'finished after stop or mid-turn without native wake, across empty or split observations');
same(got.find(([id])=>id==='twice')[1].includes('#17, #18'),true,'both repeats in completion sequence order');
same(got.find(([id])=>id==='reverse')[1].includes('#18, #17'),true,'opposite completion order follows event sequence, not pullRequests array order');
same(await who(11),[],'no duplicate');
more.watchEvents.push(turn('twice',12),event('twice',13,link('pending')),event('twice',17,link('passing')));
same(await who(20),['twice'],'new attempt with the same stop');
same(await who(21),[],'second completion is not sent twice');
""")

    def test_spent_checks_and_delivered_answer_are_not_alarms(self):
        scenario("spent-alarms", r"""
await begin();
chats = {
  passed: lead({payload: {pullRequests: [{watch: {until: 'merged', checksPending: false}, snapshot: {state: 'open', checksState: 'passing'}}]}}),
  answered: lead(),
  active: lead()
};
more = {workflowRuns: [{input: {replyThreadId: 'answered'}}, {input: {replyThreadId: 'active'}}], answered: ['wr0']};
same((await who(45)).sort(), ['answered', 'passed'], 'only a live alarm excuses a stopped lead');
""")

    def test_each_kind_of_alarm_silences_and_a_spent_one_does_not(self):
        scenario("lead-alarms", r"""
await begin();
process.env.STEWARD_WATCHDOG_THREADS = '0'; // the helpers below are silent for hours, which is that check's business
const pr = (watch, state) => ({payload: {pullRequests: [{number: 1, snapshot: state === undefined ? null : {state}, watch}]}});
const working = (sender) => ({turns: [['Build.', 'running']], sender});
const woken = {'watched-pr': pr({until: 'merged'}, 'open'), 'new-pr': pr({until: 'merged'}), card: {}, review: {}, helper: {}, launched: {}, native: {}};
const asleep = {'unwatched-pr': pr(undefined, 'open'), 'merged-pr': pr({until: 'merged'}, 'merged'), 'answered-card': {}, 'other-card': {}, 'ended-helper': {}, 'reused-helper': {}, 'ended-launch': {}, 'lost-native': {}};
chats = {
  ...Object.fromEntries(Object.entries({...woken, ...asleep}).map(([id, over]) => [id, lead(over)])),
  h1: working(), h2: {turns: ['Build.']}, h3: working('launched'), h4: {turns: ['Build.', ['More.', 'running']], sender: 'ended-launch'},
};
more = {
  workflowRuns: [{input: {replyThreadId: 'card'}}, {input: {notifyThreadId: 'review'}}, {input: {replyThreadId: 'answered-card'}, ended: true}, {input: {replyThreadId: 'h1', decision: 'other-card'}}],
  subagents: [['helper', 'h1'], ['ended-helper', 'h1', 'completed'], ['reused-helper', 'h2'], ['native', null, 'running', 0], ['lost-native', null, 'running', 200]].map(([thread, child, status = 'running', ago = 1]) => ({id: `s-${thread}`, thread, child, status, ago})),
};
same((await who(44.5)).sort(), Object.keys(asleep).sort(), 'the leads that nothing will wake');
""")


    def test_the_query_reads_a_store_that_t3_wrote(self):
        """The tables, the runs and the background commands are T3's own (scripts/make-t3-thread-db.py)."""
        scenario("lead-t3-made", r"""
const {WILL_WAKE_SQL} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const sql = `SELECT t.title, ${WILL_WAKE_SQL(at(0), at(-45))} AS wakes FROM orchestration_v2_projection_threads t ORDER BY t.title;`;
const rows = JSON.parse(execFileSync('sqlite3', ['-readonly', '-json', t3MadeDb(), sql], {encoding: 'utf8'}));
same(rows.map((r) => [r.title, r.wakes]), [['background', 1], ['background-done', 0], ['done', 0], ['running', 1], ['second-session', 1]], 'which of its threads T3 will wake');
""")

    def test_leads_query_uses_last_executed_index_and_excludes_idle_compaction(self):
        """Example 1: EXPLAIN QUERY PLAN uses orchestration_v2_projection_runs_last_executed_idx without TEMP B-TREE FOR ORDER BY and returns the exact same ended timestamp (including timestamped pre-start cancellations and excluding idleCompaction runs)."""
        scenario("lead-ended-index", r"""
const {LEADS_SQL} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const sql = LEADS_SQL(at(0), at(-45), new Set());
const plan = execFileSync('sqlite3', ['-readonly', t3MadeDb(), 'EXPLAIN QUERY PLAN ' + sql], {encoding: 'utf8'});
same(/USING (?:COVERING )?INDEX orchestration_v2_projection_runs_last_executed_idx\b/.test(plan), true, 'uses last_executed_idx:\n' + plan);
same(/USING (?:COVERING )?INDEX orchestration_v2_projection_runs_thread_status_idx\b/.test(plan), true, 'uses thread_status_idx for queued/pre-start-cancelled complement:\n' + plan);
same(plan.includes('TEMP B-TREE FOR ORDER BY'), false, 'no temp B-tree for ORDER BY:\n' + plan);

makeT3Db(t3DbFile, {
  threads: [
    {id: 'lead-a', title: 'Lead A'},
    {id: 'lead-prestart-latest', title: 'Lead Pre-Start Cancelled Latest'},
    {id: 'lead-prestart-only', title: 'Lead Pre-Start Cancelled Only'},
    {id: 'lead-prestart-compact', title: 'Lead Pre-Start Cancelled IdleCompaction'},
    {id: 'lead-started-cancel', title: 'Lead Cancelled After Start'},
    {id: 'lead-empty', title: 'Lead Empty'},
  ],
  runs: [
    {id: 'r1', thread: 'lead-a', ordinal: 1, status: 'completed', completedAt: at(-30)},
    {id: 'r2', thread: 'lead-a', ordinal: 2, status: 'completed', completedAt: at(-10)},
    {id: 'r3', thread: 'lead-a', ordinal: 3, status: 'queued', completedAt: null},
    {id: 'r4', thread: 'lead-a', ordinal: 4, status: 'cancelled', completedAt: at(-12), payload: {}},
    {id: 'r5', thread: 'lead-a', ordinal: 5, status: 'completed', completedAt: at(-2)},
    {id: 'rp1', thread: 'lead-prestart-latest', ordinal: 1, status: 'completed', completedAt: at(-30)},
    {id: 'rp2', thread: 'lead-prestart-latest', ordinal: 2, status: 'cancelled', completedAt: at(-5), payload: {}},
    {id: 'ro1', thread: 'lead-prestart-only', ordinal: 1, status: 'cancelled', completedAt: at(-7), payload: {}},
    {id: 'rpc1', thread: 'lead-prestart-compact', ordinal: 1, status: 'completed', completedAt: at(-30)},
    {id: 'rpc2', thread: 'lead-prestart-compact', ordinal: 2, status: 'cancelled', completedAt: at(-5), payload: {}},
    {id: 'rc1', thread: 'lead-started-cancel', ordinal: 1, status: 'cancelled', completedAt: at(-14), payload: {startedAt: at(-15)}},
    {id: 're1', thread: 'lead-empty', ordinal: 1, status: 'queued', completedAt: null},
  ],
  messages: [
    {id: 'm1', thread: 'lead-a', run: 'r1', role: 'user', at: T0 - 35 * MIN, text: LEAD},
    {id: 'm5', thread: 'lead-a', run: 'r5', role: 'user', at: T0 - 2 * MIN, text: '/compact', extra: {idleCompaction: 'beforeCacheExpires'}},
    {id: 'mp1', thread: 'lead-prestart-latest', run: 'rp1', role: 'user', at: T0 - 35 * MIN, text: LEAD},
    {id: 'mo1', thread: 'lead-prestart-only', run: 'ro1', role: 'user', at: T0 - 35 * MIN, text: LEAD},
    {id: 'mpc1', thread: 'lead-prestart-compact', run: 'rpc1', role: 'user', at: T0 - 35 * MIN, text: LEAD},
    {id: 'mpc2', thread: 'lead-prestart-compact', run: 'rpc2', role: 'user', at: T0 - 5 * MIN, text: '/compact', extra: {idleCompaction: 'beforeCacheExpires'}},
    {id: 'mc1', thread: 'lead-started-cancel', run: 'rc1', role: 'user', at: T0 - 20 * MIN, text: LEAD},
    {id: 'me1', thread: 'lead-empty', run: 're1', role: 'user', at: T0 - 20 * MIN, text: LEAD},
  ],
});
const rows = JSON.parse(execFileSync('sqlite3', ['-readonly', '-json', t3DbFile, sql], {encoding: 'utf8'}));
const byId = Object.fromEntries(rows.map((r) => [r.thread_id, r.ended]));
const expected = {
  'lead-a': at(-10),
  'lead-prestart-latest': at(-5),
  'lead-prestart-only': at(-7),
  'lead-prestart-compact': at(-30),
  'lead-started-cancel': at(-14),
  'lead-empty': null,
};
same(byId, expected, 'ended matches latest non-idleCompaction completed_at including pre-start cancellations');

const legacySql = `SELECT t.thread_id, (SELECT MAX(r.completed_at) FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_messages m WHERE m.run_id = r.run_id AND json_type(m.payload_json,'$.idleCompaction') IS NOT NULL)) AS ended FROM orchestration_v2_projection_threads t ORDER BY t.thread_id`;
const legacyRows = JSON.parse(execFileSync('sqlite3', ['-readonly', '-json', t3DbFile, legacySql], {encoding: 'utf8'}));
const sorted = (obj) => Object.fromEntries(Object.keys(obj).sort().map((k) => [k, obj[k]]));
same(sorted(byId), sorted(Object.fromEntries(legacyRows.map((r) => [r.thread_id, r.ended]))), 'exact parity with legacy MAX(completed_at)');
""")

    def test_finished_repeat_puts_pull_requests_outer_before_orchestration_events(self):
        """Example 2: finishedRepeatSql puts json_each pullRequests outer (CROSS JOIN) before orchestration_events so threads with absent or pending watches visit zero orchestration_events rows, while a matching finished watch does visit them."""
        scenario("lead-repeat-cross-join", r"""
const {LEADS_SQL} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const sql = LEADS_SQL(at(0), at(-45), new Set());
const assertIndexedRepeatPlan = (dbPath, label) => {
  const lines = execFileSync('sqlite3', ['-readonly', dbPath, 'EXPLAIN QUERY PLAN ' + sql], {encoding: 'utf8'}).split('\n');
  const isTop = (l) => l.startsWith('|--') || l.startsWith('`--');
  const prIdx = lines.findIndex((l) => l.includes('SCAN pr VIRTUAL TABLE INDEX'));
  if (prIdx < 0) fail(`missing SCAN pr line in ${label} plan:\n` + lines.join('\n'));
  let start = prIdx;
  while (start > 0 && !isTop(lines[start])) start -= 1;
  let end = prIdx + 1;
  while (end < lines.length && !isTop(lines[end])) end += 1;
  const block = lines.slice(start, end);
  const blockPr = block.findIndex((l) => l.includes('SCAN pr VIRTUAL TABLE INDEX'));
  const blockEv = block.findIndex((l) => /SEARCH e USING INDEX (?:idx_orchestration_events_agent_stream_sequence|idx_orch_events_stream_sequence)\b/.test(l));
  const blockRun = block.findIndex((l) => l.includes('SEARCH orchestration_events USING INDEX orchestration_events_v2_run_updated_idx'));
  same(blockPr >= 0 && blockEv > blockPr && blockRun > blockPr, true, `${label}: pr outer before indexed e and run.updated:\n` + block.join('\n'));
};
assertIndexedRepeatPlan(t3MadeDb(), 't3MadeDb');

const pr = (state, checksState, checksPending) => ({
  pullRequests: [{number: 1, repository: 'cartwmic/dotfiles', host: 'github.com', snapshot: {state, checksState}, watch: {checksPending, startedAt: at(-20), headSha: 'abc'}}],
});
const inertThreads = [
  {id: 'no-pr', title: 'No PR', payload: {}},
  {id: 'empty-pr', title: 'Empty PR', payload: {pullRequests: []}},
  {id: 'pending-state', title: 'Pending State', payload: pr('open', 'pending', 0)},
  {id: 'pending-flag', title: 'Pending Flag', payload: pr('open', 'passing', 1)},
  {id: 'merged-pr', title: 'Merged PR', payload: pr('merged', 'passing', 0)},
];
makeT3Db(t3DbFile, {
  threads: inertThreads,
  runs: inertThreads.map((t, i) => ({id: 'r-' + i, thread: t.id, ordinal: 1, status: 'completed', completedAt: at(-10)})),
  messages: inertThreads.map((t, i) => ({id: 'm-' + i, thread: t.id, run: 'r-' + i, role: 'user', at: T0 - 20 * MIN, text: LEAD})),
});
assertIndexedRepeatPlan(t3DbFile, 't3DbFile');
const runWithVmSteps = (query) => {
  const out = execFileSync('sqlite3', ['-readonly', '-cmd', '.stats vmstep', '-json', t3DbFile, query], {encoding: 'utf8'});
  const match = out.match(/(?:^|\n)VM-steps:\s*(\d+)\s*$/);
  if (!match) fail('missing VM-steps in sqlite3 output:\n' + out);
  const body = out.slice(0, match.index).trim();
  return {rows: body ? JSON.parse(body) : [], vmSteps: Number(match[1])};
};
execFileSync('sqlite3', ['-bail', t3DbFile], {
  input: `INSERT INTO orchestration_events VALUES (NULL, 'unrelated-thread', 2, 'thread', 'thread.other', '${at(-18)}', '{}');`,
});
const inertBaseline = runWithVmSteps(sql);
const expectedInert = {'no-pr': null, 'empty-pr': null, 'pending-state': null, 'pending-flag': null, 'merged-pr': null};
same(Object.fromEntries(inertBaseline.rows.map((r) => [r.thread_id, r.repeat])), expectedInert, 'inert threads return null repeat at baseline');

const insertEvents = (threadIds, countPerType) => {
  const stmts = ['BEGIN;'];
  for (const tid of threadIds) {
    for (let i = 0; i < countPerType; i += 1) {
      stmts.push(`INSERT INTO orchestration_events VALUES (NULL, '${tid}', 2, 'thread', 'thread.other', '${at(-18)}', '{}');`);
      stmts.push(`INSERT INTO orchestration_events VALUES (NULL, '${tid}', 2, 'thread', 'run.updated', '${at(-15)}', '{"status":"completed"}');`);
      stmts.push(`INSERT INTO orchestration_events VALUES (NULL, '${tid}', 2, 'thread', 'thread.pull-request-link-updated', '${at(-12)}', '{}');`);
    }
  }
  stmts.push('COMMIT;');
  execFileSync('sqlite3', ['-bail', t3DbFile], {input: stmts.join('\n')});
};
insertEvents(inertThreads.map((t) => t.id), 40);
const inertLoaded = runWithVmSteps(sql);
same(Object.fromEntries(inertLoaded.rows.map((r) => [r.thread_id, r.repeat])), expectedInert, 'inert threads return null repeat with 600 events');
same(inertLoaded.vmSteps, inertBaseline.vmSteps, 'adding 600 orchestration_events rows adds zero VM steps for inert threads on the indexed plan');

makeT3Db(t3DbFile, {
  threads: [{id: 'finished-pr', title: 'Finished PR', payload: pr('open', 'passing', 0)}],
  runs: [{id: 'rf1', thread: 'finished-pr', ordinal: 1, status: 'completed', completedAt: at(-10)}],
  messages: [{id: 'mf1', thread: 'finished-pr', run: 'rf1', role: 'user', at: T0 - 20 * MIN, text: LEAD}],
});
execFileSync('sqlite3', ['-bail', t3DbFile], {
  input: `INSERT INTO orchestration_events VALUES (NULL, 'unrelated-thread', 2, 'thread', 'thread.other', '${at(-18)}', '{}');`,
});
const finishedBaseline = runWithVmSteps(sql);
const otherEvents = ['BEGIN;'];
for (let i = 0; i < 200; i += 1) {
  otherEvents.push(`INSERT INTO orchestration_events VALUES (NULL, 'finished-pr', 2, 'thread', 'thread.other', '${at(-16)}', '{}');`);
}
otherEvents.push('COMMIT;');
execFileSync('sqlite3', ['-bail', t3DbFile], {input: otherEvents.join('\n')});
const finishedAfterOther = runWithVmSteps(sql);
const deltaOther = finishedAfterOther.vmSteps - finishedBaseline.vmSteps;
same(deltaOther > 200, true,
  `positive control (idx_orchestration_events_agent_stream_sequence e scan only) must increase VM steps: baseline=${finishedBaseline.vmSteps}, loaded=${finishedAfterOther.vmSteps}`);

execFileSync('sqlite3', ['-bail', t3DbFile], {
  input: `INSERT INTO orchestration_events VALUES (NULL, 'finished-pr', 2, 'thread', 'run.updated', '${at(-15)}', '{"status":"running"}');`,
});
const finishedAfterRunning = runWithVmSteps(sql);
same(finishedAfterOther.vmSteps - finishedAfterRunning.vmSteps > 200, true,
  `positive control (run.updated high-water cutoff skips earlier thread.other rows in e): before=${finishedAfterOther.vmSteps}, after=${finishedAfterRunning.vmSteps}`);

const runUpdatedOnly = ['BEGIN;'];
for (let i = 0; i < 200; i += 1) {
  runUpdatedOnly.push(`INSERT INTO orchestration_events VALUES (NULL, 'finished-pr', 2, 'thread', 'run.updated', '${at(-14)}', '{"status":"completed"}');`);
}
runUpdatedOnly.push('COMMIT;');
execFileSync('sqlite3', ['-bail', t3DbFile], {input: runUpdatedOnly.join('\n')});
const finishedAfterRunUpdated = runWithVmSteps(sql);
const deltaRunUpdated = finishedAfterRunUpdated.vmSteps - finishedAfterRunning.vmSteps;
same(deltaRunUpdated > deltaOther + 200, true,
  `positive control (orchestration_events_v2_run_updated_idx scan adds work beyond outer e scan): deltaRunUpdated=${deltaRunUpdated}, deltaOther=${deltaOther}`);
""")


class Rule(unittest.TestCase):
    def test_who_is_reminded_and_who_is_told_at_each_minute(self):
        run_harness("lead-rule", r"""
const {dueLeads} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const MIN = 60_000, at = (m) => new Date(m * MIN).toISOString();
const row = (over = {}) => ({thread_id: 'one', title: 'One', stop: at(1), ended: at(10), excused: 0, ...over});
const due = (now, mark, over) => { const d = dueLeads([row(over)], mark ? {one: mark} : {}, now * MIN); return [d.remind.length, d.tell.length]; };
const mark = (remindedAt, over = {}) => ({stop: at(1), remindedAt: remindedAt * MIN, told: false, ...over});
for (const [what, got, expected] of [
  ['44 minutes after the stop', due(54), [0, 0]], ['45 minutes after it', due(55), [1, 0]], ['with an alarm', due(55, undefined, {excused: 1}), [0, 0]],
  ['no run has ended', due(55, undefined, {ended: null}), [0, 0]],
  ['44 minutes after a reminder that started no turn', due(99, mark(55)), [0, 0]], ['45 minutes after it', due(100, mark(55)), [0, 1]],
  ['44 minutes after the turn of the reminder', due(104, mark(55), {ended: at(60)}), [0, 0]], ['45 minutes after it', due(105, mark(55), {ended: at(60)}), [0, 1]],
  ['told', due(5000, mark(55, {told: true})), [0, 0]], ['44 minutes after the next stop', due(244, mark(55, {told: true}), {stop: at(190), ended: at(200)}), [0, 0]],
  ['45 minutes after it', due(245, mark(55, {told: true}), {stop: at(190), ended: at(200)}), [1, 0]],
]) same(got, expected, what);
const marks = {one: mark(1), closed: mark(1)};
dueLeads([row()], marks, 0);
same(Object.keys(marks), ['one'], 'a chat that is not open any more is forgotten');
console.log(JSON.stringify({ok: true}));
""")


class Failures(unittest.TestCase):
    def test_assignment_reminder_survives_a_board_outage(self):
        scenario("lead-board-outage", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const board = `echo '[{"key":"AGENT-41","lead":"one","handoff":"Given to: one","request":true}]'`;
standIn('plane-item', board);
chats = {one: lead({turns:['You lead this job.']})};
same(await who(60), ['one'], 'assigned lead reminded');
standIn('plane-item', 'exit 1');
same(await who(70), ['coord-thread'], 'board failure');
standIn('plane-item', board);
same(await who(110), ['coord-thread'], 'escalate the original stop instead of repeating the reminder');
""")

    def test_unclaimed_notice_survives_failed_send_and_board_outage(self):
        scenario("unclaimed-retry", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const row = i => ({key:'AGENT-'+i,request:true,handoff:'',created_at:at(-i)});
const board = `echo '${JSON.stringify([row(1),row(3)])}'`;
standIn('plane-item', `echo '${JSON.stringify([row(1),row(2)])}'`);
setSendMode('fail');
const sent = async m => (await look(m)).map(([dest,text])=>[dest,text.match(/AGENT-\d+/g)]);
same(await sent(0), [['coord-thread',['AGENT-2','AGENT-1']]], 'attempt');
standIn('plane-item', board);
setSendMode('ok');
same(await sent(10), [['coord-thread',['AGENT-3','AGENT-1']]], 'retry omits resolved work and includes older loss first');
standIn('plane-item', 'exit 1');
same(await who(20), ['coord-thread'], 'missing evidence');
same(await who(30), [], 'not repeated');
standIn('plane-item', board);
same(await who(40), [], 'no second alert for the same missing lead');
""")

    def test_a_query_that_fails_reminds_nobody_and_is_told_once(self):
        scenario("lead-query", r"""
await begin();
chats = {one: lead()};
lost = true;
const sent = await look(300);
same([sent.length, sent[0][0], sent[0][1].includes('cannot read which leads have an alarm')], [1, 'coord-thread', true], 'told as a check that does not work');
same(await who(310), [], 'once');
lost = false;
same(await who(320), ['one'], 'it works again');
""")

    def test_a_reminder_that_was_not_sent_is_sent_at_the_next_scan_and_one_that_arrived_is_not_sent_twice(self):
        scenario("lead-unsent", r"""
process.env.ASK_OWNER_T3_DB = t3DbFile;
await begin();
chats = {one: lead()};
setSendMode('fail');
const [[, text]] = await look(50);
same(leadRows(), [], 'not sent, so no row');
setSendMode('ok');
same((await look(60)).map(([t, again]) => [t, again === text]), [['one', true]], 'the same text again');
// The state file loses the mark, as when an overlapping scan writes over it. T3's record still has the message.
const file = path.join(opsDir, 'watchdog-alerted.json');
fs.writeFileSync(file, JSON.stringify({...JSON.parse(fs.readFileSync(file, 'utf8')), leads: {}}));
chats.one.turns.push(text);
same(await who(110), [], 'it is there already');
""")


    def test_pace_check_held_lead_is_not_reminded_or_reported_idle(self):
        scenario("lead-pace-held", r"""
setHeld(['held_lead']);
await begin();
chats = {held_lead: lead(), idle_lead: lead()};
same(await who(50), ['idle_lead'], 'only unheld idle lead is reminded');
same((await look(100)).map(([id,text]) => [id, text.match(/lead [^ ]+/g)]),
     [['coord-thread',['lead idle_lead']]], 'only unheld idle lead is reported to coordinator');
setHeld([]);
same(await who(110), ['held_lead'], 'released lead is reminded once pace-check no longer holds it');
""")

    def test_held_lead_covers_only_its_assignment(self):
        scenario("held-title", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const id = 'mentions-AGENT-651';
setHeld([id]);
chats = {[id]: lead()};
const board = [{key:'AGENT-650',lead:id,handoff:'Given to: '+id},{key:'AGENT-651',handoff:''}]
  .map(row => ({...row,request:true,created_at:at(-100)}));
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
same((await look(60)).map(([dest,text]) => [dest,text.match(/AGENT-\d+/g)]),
     [['coord-thread',['AGENT-651']]], 'a hold does not claim the task mentioned in the title');
""")

    def test_hold_cancels_pending_idle_and_stalled_reports_until_release(self):
        scenario("held-retry", r"""
await begin();
chats = {idle:lead()};
same(await who(50), ['idle'], 'reminder');
chats.stalled = {turns:[['Check status','waiting']],ago:45};
const reports = async m => (await look(m)).map(([dest,text]) => [dest,text.includes('lead idle '),text.includes('stalled thread stalled ')]);
setHeld(['stalled']);
same(await reports(60), [], 'no initial stall report during hold');
setHeld([]);
setSendMode('fail');
same(await reports(100), [['coord-thread',true,true]], 'both reports failed delivery');
setHeld(['idle','stalled']);
setSendMode('ok');
same(await reports(110), [], 'no retries during hold');
setHeld([]);
same(await reports(120), [['coord-thread',true,true]], 'both still due after release');
same(await reports(130), [], 'once');
""")

    def test_assigned_coordinator_helper_covers_board_item_while_open(self):
        scenario("assigned-helper", r"""
await begin();
process.env.STEWARD_HOSTNAME = 'omarchy';
const helperId = 'thread:delegated-task:helper-1';
const board = [{key:'AGENT-650', lead:helperId, handoff:'Given to: ' + helperId, request:true, created_at:at(-100), updated_at:at(0)}];
standIn('plane-item', `echo '${JSON.stringify(board)}'`);
chats = {[helperId]: {turns:['Inspect watchdog.'], payload:{lineage:{relationshipToParent:'subagent'}}}};
same(await who(0), [], 'open coordinator helper covers board item');
chats[helperId].payload.pinnedAt = at(1);
same(await who(60), [], 'open coordinator helper is not reminded as a top-level lead and still covers item');
chats[helperId].payload = {lineage:{relationshipToParent:'subagent'}, settledAt: at(61)};
const sent = await look(70);
same(sent.map(([id, text]) => [id, text.match(/AGENT-\d+/g)]), [['coord-thread', ['AGENT-650']]], 'settled helper no longer covers item');
""")


if __name__ == "__main__":
    unittest.main()
