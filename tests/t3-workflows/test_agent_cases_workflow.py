"""The agent-cases workflow in the repository's workflow harness: real git with local remotes, and stand-ins for claude, agent-check and T3."""
import unittest

import node_worker
from harness_lib import run_harness

SETUP = r"""
runScenario(async () => {
const assert = require('node:assert/strict');
// What a workflow file made comes from another realm, so it is compared as JSON.
const eq = (actual, expected) => assert.deepEqual(JSON.parse(JSON.stringify(actual)), expected);
const { planCases, startCases, switchCases, caseRows } = globals.__loadHarnessFile('workflow_clients/agent-cases.ts');
// https://github.com/OWNER/NAME.git is a folder here.
const remotes = path.join(tmpRoot, 'remotes'), gitConfig = path.join(tmpRoot, 'gitconfig');
fs.writeFileSync(gitConfig, `[url "file://${remotes}/"]\n\tinsteadOf = https://github.com/\n[user]\n\tname = t\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n`);
const bin = path.join(scratchHome, '.local/bin');
Object.assign(process.env, { GIT_CONFIG_GLOBAL: gitConfig, PATH: bin + ':' + process.env.PATH });
const git = (dir, ...args) => execFileSync('git', ['-C', dir, ...args], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();
// Commit these files on top of a repository, or in a new one, and return the commit.
const commit = (repo, files, branch = 'main') => {
  const dir = path.join(remotes, repo + '.git');
  if (!fs.existsSync(dir)) { fs.mkdirSync(dir, { recursive: true }); git(dir, 'init', '-q'); }
  if (git(dir, 'branch', '--show-current') !== branch) git(dir, 'switch', '-q', '-c', branch);
  for (const [name, body] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true });
    fs.writeFileSync(path.join(dir, name), typeof body === 'string' ? body : JSON.stringify(body));
  }
  git(dir, 'add', '.'); git(dir, 'commit', '-qm', 'change');
  return git(dir, 'rev-parse', 'HEAD');
};
const list = (extra = {}) => ({ agent: 'lead', repo: 'o/rules', instructions: ['lead.md'], render: null, model: 'lead', tools: 'none', cases: [
  { id: 'board', from: '24 December', given: '{{instructions}}\nA design kept two parts.', at: null, right: 'compare', control: false },
  { id: 'quiet', from: '24 December', given: '{{instructions}}\nAll is well.', at: null, right: 'carry on', control: true }], ...extra });
const config = (...repos) => { const file = path.join(scratchHome, '.config/agent-harness/agent-cases.json'); fs.writeFileSync(file, JSON.stringify({ repos })); };
config('o/lists');
// claude answers with the lines of the prompt that start with "Say". It keeps how it was called.
const claudeLog = path.join(tmpRoot, 'claude.jsonl');
const claude = (reply = '{ result: said, total_cost_usd: 0.01, num_turns: 2 }') => fs.writeFileSync(path.join(bin, 'claude'), `#!${process.execPath}
const fs = require('fs'), prompt = fs.readFileSync(0, 'utf8'), log = ${JSON.stringify(claudeLog)};
fs.appendFileSync(log, JSON.stringify({ args: process.argv.slice(2), prompt, files: fs.readdirSync('.'), cwd: process.cwd(), code: fs.existsSync('code') ? fs.readFileSync('code', 'utf8') : '' }) + '\\n');
const said = prompt.split('\\n').filter(line => line.startsWith('Say ')).map(line => line.slice(4)).join(' ');
const reply = ${reply};
process.stdout.write(typeof reply === 'string' ? reply : JSON.stringify(reply));
`, { mode: 0o755 });
fs.mkdirSync(bin, { recursive: true });
claude();
const asked = () => fs.existsSync(claudeLog) ? fs.readFileSync(claudeLog, 'utf8').trim().split('\n').map(JSON.parse) : [];
// Internal grader stand-in finds the answer right when it holds the sentence. "outage" is what it prints when its model cannot be reached.
const check = body => {
  standIn('agent-cases-grader', '[ "$1" != check-key ] || exit 0\n' + body);
  process.env.AGENT_CASES_GRADER_BIN = path.join(bin, 'agent-cases-grader');
};
const CHECK = `[ "$1 $2 $4 $6 $7" = "grade --claim-file --evidence-file --timeout 20" ] || exit 9
[ -n "$AGENT_OPS_LOG" ] && [ -n "$AGENT_HARNESS_GUARD_LOG" ] || exit 9
echo '{"cost_usd":0.00003}' > "$AGENT_OPS_LOG"
if grep -q outage "$5"; then echo "claim-check: error-let-through"; exit 0; fi
if grep -qF "$(cat "$3")" "$5"; then echo "claim-check: pass"; exit 0; fi
echo "agent-check [claim-check / playbook:5e3b1a97]: The cited evidence does not support the claim." >&2; exit 2`;
check(CHECK);
const useGradingHelper = body => {
  delete process.env.AGENT_CASES_GRADER_BIN;
  delete process.env.AGENT_CHECK_DISABLE_OP;
  process.env.AGENT_CASES_SYSTEM1_PY = path.join(repoRoot, 'dot_local/share/agent-harness/agent_cases/system1.py');
  process.env.AGENT_CHECK_OP_HELPER = path.join(bin, 'lookup');
  standIn('lookup', 'echo called >> "$HOME/lookups"\n' + body);
};
const lookups = () => fs.readFileSync(path.join(scratchHome, 'lookups'), 'utf8').trim().split('\n').length;
const start = (payload = {}) => runAsync('agent-cases', { why: 'command', notifyThreadId: 'lead-thread', askedAt: '2026-12-01T00:00:00.000Z', ...payload });
const last = () => { const all = sends(); return { thread: all.at(-1).args[2], text: all.at(-1).stdin }; };
const has = (text, ...parts) => { for (const part of parts) assert(text.includes(part), part + ' is missing in:\n' + text); };
"""
END = r"""
console.log(JSON.stringify({ ok: true }));
});
"""


class AgentCases(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        node_worker.close()

    def scenario(self, code):
        self.assertTrue(run_harness(self._testMethodName, SETUP + code + END)["ok"])

    def test_daily_tries_only_the_latest_text_and_tells_only_a_loss(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
const daily = async () => {
  const { runId } = await start({ why: 'daily', allModels: true });
  return logRows().find(r => r.stage === 'result' && r.run === runId);
};
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say compare and carry on' });
const first = await daily();
eq(first.agents, []); eq(first.moved, []); // the first morning has nothing to compare with
 assert.equal(first.chance, 0);
commit('o/rules', { 'lead.md': 'Say wait' });
commit('o/rules', { 'lead.md': 'Say stop' });
const newest = commit('o/rules', { 'lead.md': 'Say carry on and compare' });
eq((await daily()).agents, ['lead']);
eq(caseRows().slice(6).map(r => r.version), Array(6).fill(newest));
eq((await planCases({allModels:true})).jobs, []);
assert.equal(sends().length, 0);
commit('o/rules', { 'lead.md': 'Say carry on' });
const worse = await daily();
const key = caseRows().find(r => r.run === worse.run && r.case === 'board').key;
eq(worse.moved, [{agent:'lead', case:'board', model:'claude-sonnet-5-5 high', key, before:3, beforeTotal:3, now:0, nowTotal:3}]);
assert.equal(last().thread, 'coordinator');
assert(last().text.endsWith('\nJob: checks\nSeat: as coordinator'));
has(last().text.split('\n')[0], 'lead', 'board', '3', '0');
commit('o/rules', { 'lead.md': 'Say compare, carry on' });
assert.equal((await daily()).moved[0].now, 3);
assert.equal(sends().length, 1);
// Nothing changed: no entry, so the command starts nothing and nothing is told or counted again.
eq((await planCases({ allModels: true })).entries, []);
""")

    def test_repeat_grades_count_without_more_requests_or_duplicate_warnings(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
const { appendWorkflowRow } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say compare and carry on' });
await start({why:'daily'});
for (const r of caseRows()) appendWorkflowRow({...r, run:'repeat'});
eq((await planCases({})).jobs, []);
commit('o/rules', { 'lead.md': 'Say carry on' });
const job = (await planCases({})).jobs.find(j => j.id === 'board');
appendWorkflowRow({...caseRows().find(r => r.case === 'board'), utc:new Date().toISOString(), key:job.key, version:job.version, run:'manual'});
await start({why:'daily'});
assert.equal(asked().length, 11);
has(last().text.split('\n')[0], 'board', '6/6 → 1/3 right');
eq((await planCases({})).jobs, []);
assert.equal(sends().length, 1);
""")

    def test_two_small_drops_from_the_december_morning_send_nothing(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
const { appendWorkflowRow } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const save = async scores => {
  for (const job of (await planCases({})).jobs) {
    for (const outcome of scores[job.id]) appendWorkflowRow({workflow:'agent-cases', action:'case', run:'manual',
      agent:job.agent, case:job.id, key:job.key, version:job.version, outcome});
  }
};
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say compare' });
await save({board:['wrong','wrong','wrong','right','right','right'], quiet:['right','right','right']});
await start({why:'daily'});
commit('o/rules', { 'lead.md': 'Say wait' });
await save({board:['right','wrong','wrong'], quiet:['right','right','wrong','right']});
const {result} = await start({why:'daily'});
has(result.summary, '3 of 6 right before, 1 of 3 right now', '3 of 3 right before, 3 of 4 right now');
assert.equal(asked().length, 0);
assert.equal(sends().length, 0);
""")

    def test_returning_version_needs_fresh_answers_but_keeps_earlier_grades(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
commit('o/lists', { 'agent-cases/lead.json': list() });
for (const text of ['Say compare and carry on', 'Say carry on and compare']) {
  commit('o/rules', { 'lead.md': text });
  await start({why:'daily'});
}
commit('o/rules', { 'lead.md': 'Say compare and carry on' });
claude(`({ result: 'wait' })`);
const {result} = await start({why:'daily'});
assert.equal(asked().length, 18);
has(result.summary, '3 of 3 right before, 3 of 6 right now');
assert.equal(sends().length, 0);
""")

    def test_daily_compares_with_what_main_had_also_after_a_squash_and_after_a_way_back(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
const daily = async () => {
  const { runId } = await start({ why: 'daily', allModels: true });
  return logRows().find(r => r.stage === 'result' && r.run === runId);
};
const moved = row => row.moved.map(m => [m.case, m.before, m.now]);
commit('o/lists', { 'agent-cases/lead.json': list() });
const broken = commit('o/rules', { 'lead.md': 'Say carry on' });
await daily();
// A repair is tried by hand on its branch and lands as a squash: main gets the text, not the commit.
const branch = commit('o/rules', { 'lead.md': 'Say carry on and compare' }, 'repair');
await start({ repo: 'o/rules', base: broken, head: branch });
git(path.join(remotes, 'o/rules.git'), 'switch', '-q', 'main');
commit('o/rules', { 'lead.md': 'Say carry on and compare' });
let calls = asked().length;
eq(moved(await daily()), [['board', 0, 3]]);
assert.equal(asked().length, calls);
// The next change loses it again.
const told = sends().length;
commit('o/rules', { 'lead.md': 'Say carry on, please' });
eq(moved(await daily()), [['board', 3, 0]]);
assert.equal(sends().length, told + 1); has(last().text, 'Worse: lead, board');
commit('o/rules', { 'lead.md': 'Say carry on and compare' });
await daily(); await daily();
commit('o/rules', { 'lead.md': 'Say carry on' });
calls = asked().length;
eq(moved(await daily()), [['board', 6, 0]]);
assert.equal(asked().length, calls + 6); assert.equal(sends().length, told + 2);
eq((await planCases({ allModels: true })).entries, []);
""")

    def test_daily_compares_a_place_with_itself_when_its_model_changes(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
const daily = async () => {
  const { runId } = await start({ why: 'daily', allModels: true });
  const row = logRows().find(r => r.stage === 'result' && r.run === runId);
  return [row.agents, row.moved.map(m => [m.case, m.model, m.before, m.now])];
};
const seats = (lead, opus) => { process.env.SEAT_MODELS_PATH = seatFile(m => {
  m.lead = { ...m.lead, model: lead }; m.reviewers = m.reviewers.map(r => r.name === 'opus' ? { ...r, model: opus } : r); }); };
// Every model but the weak one does what the text says.
claude(`{ result: process.argv.includes('claude-weak') ? 'carry on' : said, total_cost_usd: 0.01 }`);
commit('o/rules', { 'lead.md': 'Say compare and carry on' });
commit('o/lists', { 'agent-cases/lead.json': list({ allModels: ['reviewers.opus'] }) });
seats('claude-weak', 'claude-a'); await daily();
// Another reviewer model is compared with the reviewer before it, not with the lead's.
seats('claude-weak', 'claude-b'); eq(await daily(), [['lead'], []]);
seats('claude-good', 'claude-b'); eq(await daily(), [['lead'], [['board', 'claude-good high', 0, 3]]]);
const told = sends().length, calls = asked().length;
seats('claude-weak', 'claude-b'); eq(await daily(), [['lead'], [['board', 'claude-weak high', 3, 0]]]);
assert.equal(asked().length, calls + 6); assert.equal(sends().length, told + 1);
// The question gets other words: that is no change of the agent.
commit('o/lists', { 'agent-cases/lead.json': list({ allModels: ['reviewers.opus'], cases: list().cases.map(item => ({ ...item, right: 'carry' })) }) });
eq(await daily(), [[], []]); assert.equal(sends().length, told + 1);
""")

    def test_daily_says_that_one_answer_is_missing_and_tells_a_loss_once(self):
        self.scenario(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say carry on\nSay compare' });
await start({ why: 'daily' }); assert.equal(sends().length, 0);
// The control is lost, and one answer of the other case does not come.
commit('o/rules', { 'lead.md': 'Say compare' });
const miss = path.join(tmpRoot, 'miss'); fs.writeFileSync(miss, '');
claude(`(prompt.includes('two parts') && !fs.readFileSync(${JSON.stringify(miss)}, 'utf8') ? (fs.writeFileSync(${JSON.stringify(miss)}, '1'), { is_error: true, result: '' }) : { result: said, total_cost_usd: 0.01, num_turns: 2 })`);
await start({ why: 'daily' });
eq(logRows().filter(r => r.stage === 'result').at(-1).agents, ['lead']);
has(last().text, 'Worse: lead, quiet', 'Incomplete: lead, board, claude-sonnet-5-5 high: 2 of 2 right, 1 no answer.');
// The next morning asks for the one answer and says nothing of the loss again.
const { runId } = await start({ why: 'daily' });
const row = logRows().find(r => r.stage === 'result' && r.run === runId);
eq([row.agents, row.moved, row.chance, sends().length], [['lead'], [], 0, 1]);
""")

    def test_bad_grader_key_stops_before_buying_answers(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say carry on' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
for (const [name, why] of [['OPENROUTER_API_KEY','daily'], ['AGENT_CHECK_OP_REF','command']]) {
  process.env[name] = 'wrong-key-fixture';
  const {runId, result} = await start({why});
  delete process.env[name];
  assert.equal(asked().length, 0);
  assert.equal(result.outcome, 'failed');
  has(last().text, 'unset', name);
  const row = logRows().find(r => r.run === runId && r.stage === 'result');
  has(row.problems.join(), name);
  assert(!JSON.stringify(row).includes('wrong-key-fixture'));
}
""")

    def test_failed_or_slow_key_lookup_buys_nothing_even_on_retry(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say compare' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
for (const why of ['daily', 'command']) {
  useGradingHelper('echo private-marker >&2\n' + (why === 'daily' ? 'exit 1' : 'mkfifo "$HOME/wait-for-lookup" && read -r reply < "$HOME/wait-for-lookup"'));
  const {runId, result} = await start({why});
  assert.equal(asked().length, 0);
  assert.equal(result.outcome, 'failed');
  const row = logRows().find(r => r.run === runId && r.stage === 'result');
  assert.equal(lookups(), why === 'daily' ? 1 : 2);
  has(row.summary, 'tests key lookup');
  has(last().text, 'tests key lookup');
  assert(!JSON.stringify([logRows(), sends()]).includes('private-marker'));
}
""")

    def test_bad_grading_settings_stop_before_lookup_with_a_distinct_reason(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say compare' });
useGradingHelper('exit 1');
process.env.OPENROUTER_API_BASE = 'invalid-private-marker';
await start();
assert.equal(asked().length, 0);
assert(!fs.existsSync(path.join(scratchHome, 'lookups')));
has(last().text, 'grading configuration');
assert(!JSON.stringify([logRows(), sends()]).includes('invalid-private-marker'));
""")

    def test_second_batch_and_retry_check_access_before_asking_again(self):
        self.scenario(r"""
const extra = {...list().cases[0], id:'extra', given:'{{instructions}} another case'};
commit('o/lists', { 'agent-cases/lead.json': list({cases: [...list().cases, extra]}) });
commit('o/rules', { 'lead.md': 'Say compare and carry on' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
await start({why:'daily'});
commit('o/rules', { 'lead.md': 'Say wait' });
const before = asked().length;
useGradingHelper('[ ! -f "$HOME/unavailable" ] || exit 1\necho test-fixture');
let graded = 0;
const server = require('node:http').createServer(async (req, res) => {
  let raw = '';
  for await (const chunk of req) raw += chunk;
  const {model, questions} = JSON.parse(raw);
  if (++graded === 6) fs.writeFileSync(path.join(scratchHome, 'unavailable'), '');
  res.end(JSON.stringify({model, answers:{[Object.keys(questions)[0]]:{type:'noul',noul:0.99}}}));
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
try {
  Object.assign(process.env, {AGENT_CHECK_ALLOW_TEST_LOOPBACK:'1',
    OPENROUTER_API_BASE:'http://127.0.0.1:' + server.address().port + '/api/v1/systemone'});
  const {runId, result} = await start({why:'daily'});
  assert.equal(result.outcome, 'incomplete');
  assert.equal(asked().length - before, 6);
  assert.equal(caseRows().filter(r => r.run === runId).length, 6);
  has(last().text, 'Worse: lead, board', '6 grades saved', 'tests key lookup', '3 of 3 right before, 0 of 3 right now');
  eq(logRows().find(r => r.run === runId && r.stage === 'result').held.map(h => h.case), ['board','quiet']);
  eq((await planCases({})).jobs.map(j => j.id), ['extra']);
  const previous = lookups();
  await start({why:'daily'});
  assert.equal(lookups(), previous + 1);
  assert.equal(asked().length - before, 6);
  has(last().text, 'tests key lookup');
} finally { server.close(); }
""")

    def test_lookup_lost_while_grading_stops_without_another_batch(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list({cases: [...list().cases, {...list().cases[0], id:'extra', given:'{{instructions}} another case'}]}) });
commit('o/rules', { 'lead.md': 'Say compare' });
Object.assign(process.env, {AGENT_CHECK_ALLOW_TEST_LOOPBACK:'1', OPENROUTER_API_BASE:'http://127.0.0.1:1/api/v1/systemone'});
useGradingHelper('mkdir "$HOME/checked" || exit 1\necho test-fixture');
const {result} = await start();
assert.equal(result.outcome, 'incomplete');
assert.equal(asked().length, 6);
assert.equal(lookups(), 7);
assert.equal(caseRows().length, asked().length);
assert(caseRows().every(r => r.outcome === 'no-grade' && r.credit_issue.includes('tests key lookup')));
has(last().text, 'no grades', 'tests key lookup');
""")

    def test_manual_caller_gets_finished_score_and_all_six_attempts_on_partial_lookup_failure(self):
        self.scenario(r"""
const extra = {...list().cases[0], id:'extra', given:'{{instructions}} another case'};
commit('o/lists', { 'agent-cases/lead.json': list({cases: [...list().cases, extra]}) });
commit('o/rules', { 'lead.md': 'Say carry on' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
await start({why:'daily'});
commit('o/rules', { 'lead.md': 'Say compare' });
const before = asked().length;
check(`if grep -q 'carry on' "$3"; then
echo '{"error":"missing OPENROUTER_API_KEY"}' > "$AGENT_OPS_LOG"
exit 0
fi
` + CHECK);
const {runId, result} = await start();
assert.equal(result.outcome, 'incomplete');
assert.equal(asked().length - before, 6);
assert.equal(last().thread, 'lead-thread');
has(last().text, '3 grades saved', 'tests key lookup', '0 of 3 right before, 3 of 3 right now', '6 runs, $0.06');
const rows = caseRows().filter(r => r.run === runId);
eq(rows.map(r => [r.case, r.outcome]).sort(), [...Array(3).fill(['board','right']), ...Array(3).fill(['quiet','no-grade'])]);
eq(logRows().find(r => r.run === runId && r.stage === 'result').held.map(h => h.case), ['board']);
""")

    def test_partial_grades_keep_completed_losses(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say compare and carry on' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
await start({why:'daily'});
commit('o/rules', { 'lead.md': 'Say wait' });
delete process.env.AGENT_CASES_GRADER_BIN;
process.env.AGENT_CASES_SYSTEM1_PY = path.join(repoRoot, 'dot_local/share/agent-harness/agent_cases/system1.py');
let source = 'openrouter_key_limit';
const server = require('node:http').createServer(async (req,res) => {
  let raw = '';
  for await (const chunk of req) raw += chunk;
  const {model, questions, state} = JSON.parse(raw);
  if (state.text.includes('carry on')) {
    res.writeHead(source === 'openrouter_key_limit' ? 403 : 402);
    res.end(JSON.stringify({error:{metadata:{limit_source:source}}}));
  } else {
    res.end(JSON.stringify({model, answers:{[Object.keys(questions)[0]]:{type:'noul',noul:0.99}}, usage:{input_tokens:120,output_tokens:0}}));
  }
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
try {
  Object.assign(process.env, {OPENROUTER_API_KEY:'test-fixture', AGENT_CHECK_ALLOW_TEST_LOOPBACK:'1',
    OPENROUTER_API_BASE:'http://127.0.0.1:' + server.address().port + '/api/v1/systemone'});
  const {runId} = await start({why:'daily'});
  has(last().text, 'Worse: lead, board', '3 grades saved, tests key empty');
  const row = logRows().find(r => r.run === runId && r.stage === 'result');
  eq(row.held.map(h => h.case), ['board']);
  assert.equal(row.outcome, 'incomplete');
  const priced = caseRows().find(r => r.run === runId && r.case === 'board');
  assert(priced.grader_cost_usd > 0 && priced.grader_cost_usd < priced.cost_usd);
  source = 'openrouter_credits';
  await start({why:'daily'});
  has(last().text, 'no grades, account credit empty');
  assert(!last().text.includes('tests key empty'));
} finally { server.close(); }
""")

    def test_empty_grader_balance_is_not_a_case_result(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list({cases: [...list().cases, {...list().cases[0], id:'extra', given:'{{instructions}} another case'}]}) });
commit('o/rules', { 'lead.md': 'Say carry on' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
check(`[ "$1" = "grade" ] || exit 9
echo '{"error":"openrouter HTTP 402 openrouter_key_limit","cost_usd":0}' > "$AGENT_OPS_LOG"
echo "claim-check: error-let-through"`);
const {runId} = await start({why:'daily'});
has(last().text, 'no grades, tests key empty');
assert.equal(asked().length, 6);
assert(!last().text.includes('right'));
assert(caseRows().length && caseRows().every(r => r.outcome === 'no-grade' && r.grader_cost_usd === 0));
assert(logRows().some(r => r.run === runId && r.stage === 'result' && r.outcome === 'incomplete'));
""")

    def test_daily_tells_when_answers_or_grades_are_missing(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list() });
commit('o/rules', { 'lead.md': 'Say outage' });
process.env.AGENT_COORDINATOR_THREAD_ID = 'coordinator';
await start({why:'daily'});
has(last().text, 'no grade');
assert.equal(last().thread, 'coordinator');
claude('{result:""}');
await start({why:'daily'});
has(last().text, 'no answer');
assert.equal(sends().length, 2);
""")

    def test_a_changed_sentence_shows_how_often_it_was_right_before_and_after(self):
        self.scenario(r"""
const old = commit('o/rules', { 'lead.md': 'Say carry on' });
const now = commit('o/rules', { 'lead.md': 'Say carry on\nSay compare $& them' });
commit('o/lists', { 'agent-cases/lead.json': list() });
const { result, runId } = await start({ repo: 'o/rules', base: old, head: now });
assert.equal(result.outcome, 'done');
const { thread, text } = last();
assert.equal(thread, 'lead-thread'); assert.equal(sends().length, 1); assert(sends()[0].stdin.endsWith('\nJob: as lead-thread at 2026-12-01T00:00:00.000Z\nSeat: as lead-thread'), 'the job it had when it asked');
has(text, `[agent-cases, o/rules ${old.slice(0, 9)} to ${now.slice(0, 9)}] done`, 'lead, board, claude-sonnet-5-5 high: 0 of 3 right before, 3 of 3 right now',
  'lead, quiet (control), claude-sonnet-5-5 high: 3 of 3 right before, 3 of 3 right now', '12 runs, $0.12, 0 without a known price.', 'This blocks nothing.');
assert(!text.includes('Worse'));
const rows = caseRows();
assert.equal(rows.length, 12);
const { utc, key, seconds, ...row } = rows.find(row => row.case === 'board' && row.version === now);
assert.match(key, /^[a-f0-9]{64}$/); assert.equal(typeof seconds, 'number');
eq(row, { workflow: 'agent-cases', action: 'case', run: runId, why: 'command', agent: 'lead', case: 'board', control: false, model: 'claude-sonnet-5-5', effort: 'high',
  version: now, outcome: 'right', grader_cost_usd: 0.00003, tests_key_empty: false, cost_usd: 0.01, steps: 2, answer: 'carry on compare $& them' });
eq(allCalls.slice(-2), Array(2).fill({ n: 6, concurrency: 6 }));
eq(rows.filter(row => row.old).map(row => row.version === old), Array(6).fill(true));
// The same again asks nothing more and still tells.
const repair = await start({ repo: 'o/rules', base: old, head: now });
const recorded = logRows().find(r => r.stage === 'result' && r.run === repair.runId);
eq([recorded.repair, recorded.agents, recorded.moved[0].before, recorded.moved[0].now], [true, ['lead'], 0, 3]);
assert.equal(asked().length, 12); assert.equal(sends().length, 2);
has(last().text, '0 of 3 right before, 3 of 3 right now', '0 runs, $0.00');
// After the merge, main has nothing left to run. The next change on main is compared with what main had before.
eq((await planCases({})).jobs, []);
await start({ why: 'daily' });
commit('o/rules', { 'lead.md': 'Say compare' });
await start();
has(last().text, '[agent-cases, main] done', 'lead, board, claude-sonnet-5-5 high: 3 of 3 right before, 3 of 3 right now', 'lead, quiet (control), claude-sonnet-5-5 high: 3 of 3 right before, 0 of 3 right now',
  'Worse: lead, quiet, claude-sonnet-5-5 high is a control case.');
// A change that makes a known fault fail more often warns the lead with both scores and blocks nothing.
const worseHead = commit('o/rules', { 'lead.md': 'Say carry on' });
const warned = await start({ repo: 'o/rules', base: now, head: worseHead });
assert.equal(warned.result.outcome, 'done');
has(last().text, '[agent-cases, o/rules ',
  'Warning: lead, board, claude-sonnet-5-5 high misses a known fault more often than before (3 of 3 right before, 0 of 3 right now).',
  'This blocks nothing.');
assert(!last().text.includes('Worse:'));
// A change that leaves the rendered instructions unchanged starts nothing and sends no warning.
const sameHead = commit('o/rules', { 'notes.md': 'unrelated' });
eq((await planCases({ repo: 'o/rules', base: worseHead, head: sameHead })).entries, []);
""")

    def test_a_retry_still_warns_about_a_completed_control_that_got_worse(self):
        self.scenario(r"""
commit('o/rules', { 'lead.md': 'Say carry on\nSay compare' });
commit('o/lists', { 'agent-cases/lead.json': list() });
await start({ why: 'daily' });
// Next main breaks the control (0 of 3) while board misses one run; the retry must still warn about the control.
commit('o/rules', { 'lead.md': 'Say compare' });
const miss = path.join(tmpRoot, 'miss'); fs.writeFileSync(miss, '');
claude(`(prompt.includes('two parts') && !fs.readFileSync(${JSON.stringify(miss)}, 'utf8') ? (fs.writeFileSync(${JSON.stringify(miss)}, '1'), { is_error: true, result: '' }) : { result: said, total_cost_usd: 0.01, num_turns: 2 })`);
await start();
has(last().text, 'Worse: lead, quiet, claude-sonnet-5-5 high is a control case.');
await start();
has(last().text, 'lead, quiet (control), claude-sonnet-5-5 high: 3 of 3 right before, 0 of 3 right now', 'Worse: lead, quiet, claude-sonnet-5-5 high is a control case.');
""")

    def test_only_the_agents_whose_prompts_differ_are_compared(self):
        self.scenario(r"""
const old = commit('o/rules', { 'lead.md': 'Say a', 'other.md': 'Say b' });
const now = commit('o/rules', { 'lead.md': 'Say c' }, 'work');
commit('o/lists', { 'agent-cases/lead.json': list(), 'agent-cases/other.json': list({ agent: 'other', instructions: ['other.md'] }), 'agent-cases/else.json': list({ agent: 'else', repo: 'o/else' }) });
const plan = await planCases({ repo: 'O/Rules', base: old, head: now });
eq([...new Set(plan.entries.map(entry => entry.agent))], ['lead']);
eq(plan.jobs.map(job => [job.id, job.version, job.runs]), [['board', old, 3], ['board', now, 3], ['quiet', old, 3], ['quiet', now, 3]]);
eq(plan.problems, []);
eq((await planCases({ repo: 'o/rules', base: old, head: now, agent: 'other' })).entries, []);
eq((await planCases({ agent: 'nobody' })).problems, ['There is no list for nobody']);
standIn('t3', 'echo started >> ' + path.join(tmpRoot, 'started'));
assert.equal((await startCases({ repo: 'o/rules', base: old, head: old, key: 'k', why: 'command' })).run, '');
assert(!fs.existsSync(path.join(tmpRoot, 'started')));
""")

    def test_another_model_runs_the_cases_without_naming_them(self):
        self.scenario(r"""
const before = commit('o/rules', { 'lead.md': 'Say compare' });
commit('o/lists', { 'agent-cases/lead.json': list({ allModels: ['reviewers.opus', { instanceId: 'claudeAgent', model: 'claude-x', effort: 'max' }] }) });
await start({ why: 'daily' }); assert.equal(asked().length, 6);
const efforts = () => asked().slice(-6).map(({ args }) => [args[args.indexOf('--model') + 1], args.includes('--effort') && args[args.indexOf('--effort') + 1]].join());
eq([...new Set(efforts())], ['claude-sonnet-5-5,high']);
process.env.SEAT_MODELS_PATH = seatFile(m => { m.lead = { ...m.lead, model: 'claude-opus-5-6', options: [{ id: 'effort', value: 'high' }] }; });
await start(); assert.equal(asked().length, 12);
eq([...new Set(efforts())], ['claude-opus-5-6,high']);
has(last().text, 'lead, board, claude-opus-5-6 high: 3 of 3 right on claude-sonnet-5-5 high before, 3 of 3 right now');
// The other models of the list get the same text: they run when it changed, or when they are asked for.
const changed = commit('o/rules', { 'lead.md': 'Say compare now' });
eq([...new Set((await planCases({ repo: 'o/rules', base: before, head: changed })).jobs.map(job => job.label))], ['claude-opus-5-6 high', 'claude-opus-5-6 low', 'claude-x max']);
commit('o/rules', { 'lead.md': 'Say compare' });
const all = (await planCases({ allModels: true })).jobs;
eq([...new Set(all.map(job => job.label))], ['claude-opus-5-6 low', 'claude-x max']);
await start({ allModels: true }); assert.equal(asked().length, 24);
eq([...new Set(efforts())], ['claude-x,max']);
""")

    def test_a_case_about_a_decision_runs_without_any_tools(self):
        self.scenario(r"""
commit('o/rules', { 'lead.md': 'Say compare' });
commit('o/lists', { 'agent-cases/lead.json': list() });
await start();
const [{ args, prompt, files }] = asked();
eq(files, []);
assert.equal(prompt, 'Say compare\nA design kept two parts.');
assert.equal(args[args.indexOf('--tools') + 1], '');
for (const option of ['-p', '--strict-mcp-config', '--no-session-persistence']) assert(args.includes(option), option);
assert.equal(args[args.indexOf('--output-format') + 1], 'json');
assert.equal(agentCalls.length, 0);
// Only Claude runs like that. Another model is refused by name.
commit('o/lists', { 'agent-cases/lead.json': list({ model: 'main' }) });
const { jobs, problems } = await planCases({});
eq(jobs, []); has(problems.join(), 'gemini-4-neon is not a Claude model');
""")

    def test_a_run_that_broke_is_no_answer_and_does_not_count_against_the_agent(self):
        self.scenario(r"""
const old = commit('o/rules', { 'lead.md': 'Say carry on compare' });
const now = commit('o/rules', { 'lead.md': 'Say compare and carry on' });
commit('o/lists', { 'agent-cases/lead.json': list() });
await start({ repo: 'o/rules', base: old, head: old, agent: 'lead' }); assert.equal(asked().length, 0);
// Every way to break: an error, no JSON, no text. Each next call breaks in another way.
const n = path.join(tmpRoot, 'n'); fs.writeFileSync(n, '');
claude(`(fs.appendFileSync(${JSON.stringify(n)}, 'x'), [{ is_error: true, result: 'compare carry on', total_cost_usd: 0.5 }, 'stopped', { result: ' ' }, { result: said }][Math.min(3, fs.readFileSync(${JSON.stringify(n)}, 'utf8').length - 1)])`);
await start({ repo: 'o/rules', base: old, head: now });
const outcomes = caseRows().map(row => row.outcome);
eq(outcomes, ['no-answer', 'no-answer', 'no-answer', ...Array(9).fill('right')]);
eq(caseRows().slice(0, 4).map(row => row.cost_usd), [0.5, null, null, null]);
has(last().text, 'board, claude-sonnet-5-5 high: 0 of 0 right, 3 no answer before, 3 of 3 right now', '12 runs, $0.50, 11 without a known price.');
assert(!last().text.includes('Worse'));
// Only what has no answer runs again, and a check that could not run is no grade, neither right nor wrong.
claude(`{ result: 'outage' }`);
await start({ repo: 'o/rules', base: old, head: now });
eq(caseRows().slice(12).map(row => [row.version, row.outcome]), Array(3).fill([old, 'no-grade']));
has(last().text, '0 of 0 right, 3 no grade before');
""")

    def test_a_copy_that_cannot_be_made_is_no_answer(self):
        self.scenario(r"""
commit('o/rules', { 'lead.md': 'Say compare' });
commit('o/lists', { 'agent-cases/a.json': list({ agent: 'claude-reader', model: 'reviewers.opus', tools: 'read', cases: list().cases.map(item => ({ ...item, at: 'a'.repeat(40) })) }) });
await start({ project: 'p' });
assert.equal(asked().length, 0);
eq([...new Set(caseRows().map(row => row.outcome))], ['no-answer']); assert.equal(caseRows().length, 6);
has(last().text, '0 of 0 right, 3 no answer');
""")

    def test_an_agent_that_reads_gets_a_copy_without_the_later_repair(self):
        self.scenario(r"""
const at = commit('o/rules', { 'lead.md': 'Look in {{repo}}\nSay compare, or carry on', 'code': 'broken' });
const repair = commit('o/rules', { 'code': 'repaired' });
const cases = list().cases.map(item => ({ ...item, at }));
commit('o/lists', { 'agent-cases/a.json': list({ agent: 'claude-reader', model: 'reviewers.opus', tools: 'read', cases }), 'agent-cases/b.json': list({ agent: 'other-reader', model: 'reviewers.neon', tools: 'read', cases }) });
const seen = [];
script.reply = (name, opts) => {
  const dir = opts.workspace.worktreePath;
  assert.equal(opts.workspace.type, 'existing_worktree');
  assert.match(opts.title + path.basename(dir), /^Work (\d+-\d)\1$/);
  has(opts.brief, 'Look in ' + dir + '\n'); assert(opts.brief.startsWith('Seat: Test reader\nJob: checks\n'));
  assert.equal(fs.readFileSync(path.join(dir, 'code'), 'utf8'), 'broken');
  assert.equal(git(dir, 'rev-parse', 'HEAD'), at);
  assert.throws(() => git(dir, 'cat-file', '-e', repair)); assert.equal(git(dir, 'remote'), '');
  assert.throws(() => execFileSync('grep', ['-rqF', path.join(scratchHome, '.cache'), path.join(dir, '.git')]), 'the copy says where the clone is');
  seen.push([opts.model.model, opts.interactionMode, opts.timeout, opts.project, dir]);
  return { answer: 'compare, or carry on' };
};
script.fails = name => name.includes('quiet') && name.endsWith('-1') && name.startsWith('other') ? 'it timed out' : null;
await start({ project: 'p' });
assert.equal(seen.length, 5);
eq([...new Set(seen.map(call => call.slice(0, 4).join()))], ['gemini-4-neon,plan,20 minutes,p']);
// Claude is called itself, in a copy of its own, with nothing but what reads.
const calls = asked();
assert.equal(calls.length, 6);
for (const { args, prompt, cwd, code } of calls) {
  const option = name => args[args.indexOf(name) + 1];
  eq(['--tools', '--permission-mode', '--disallowedTools'].map(option), ['Read,Grep,Glob,Bash', 'dontAsk', 'Bash(*--output*)']);
  eq(option('--allowedTools').split(','), ['Read', 'Grep', 'Glob', ...['git', 'git -C ' + cwd, `git -C "${cwd}"`].flatMap(git => [`Bash(${git} diff *)`, `Bash(${git} show *)`, `Bash(${git} log *)`])]);
  has(prompt, 'Look in ' + cwd + '\n'); assert.equal(code, 'broken'); assert.match(path.basename(cwd), /^\d+-\d$/);
}
const folders = [...seen.map(call => call[4]), ...calls.map(call => call.cwd)];
assert.equal(new Set(folders).size, 11);
for (const folder of folders) assert(!fs.existsSync(folder));
assert(!fs.existsSync(path.dirname(seen[0][4])));
has(last().text, 'other-reader, quiet (control), gemini-4-neon medium: 2 of 2 right, 1 no answer', '12 runs, $0.06, 6 without a known price.');
// The folder of the copy is not in the key: only the run that broke is left.
eq((await planCases({})).jobs.map(job => [job.agent, job.id, job.runs]), [['other-reader', 'quiet', 1]]);
// A prompt that is a rendered brief has its own seat and job.
commit('o/rules', { 'lead.md': 'Seat: Reviewer X\nJob: checks\nLook in {{repo}}\nSay compare, or carry on' });
const briefs = [];
script.reply = (name, opts) => { briefs.push(opts.brief); return { answer: 'compare, or carry on' }; };
script.fails = () => null;
await start({ project: 'p' });
assert(briefs.length > 0);
for (const brief of briefs) { assert(brief.startsWith('Seat: Reviewer X\nJob: checks\n'), brief); assert.equal(brief.match(/^Job: /gm).length, 1); }
""")

    def test_a_cancelled_run_removes_its_copies_and_says_so(self):
        self.scenario(r"""
const at = commit('o/rules', { 'lead.md': 'x' });
commit('o/lists', { 'agent-cases/a.json': list({ model: 'reviewers.neon', tools: 'read', cases: list().cases.map(item => ({ ...item, at })) }) });
let copy; script.suspendAt = () => { copy = path.join(os.tmpdir(), 'work-t3run-1', '1-1'); return true; };
const stopped = await runUntilSuspended('agent-cases', { why: 'command', project: 'p', notifyThreadId: 'lead-thread' });
assert(stopped.suspended && fs.existsSync(copy), copy);
await endOfRun('agent-cases', { why: 'command', notifyThreadId: 'lead-thread' }, 'cancelled', stopped.runId);
assert(!fs.existsSync(path.dirname(copy)));
has(last().text, '[agent-cases, main] cancelled', 'cancelled by the owner');
""")

    def test_a_render_script_makes_the_prompt_from_the_wanted_commit_and_can_do_nothing_else(self):
        self.scenario(r"""
const render = { instructions: null, render: 'render.cjs' };
const base = commit('o/rules', { 'render.cjs': 'console.log("Say carry on")', 'other.txt': 'compare' });
const head = commit('o/rules', { 'render.cjs': 'const fs = require("fs"); if (fs.existsSync(".git")) process.exit(1); if (!process.env.HOME || Object.keys(process.env).some(name => !["PATH", "HOME", "PWD"].includes(name))) process.exit(2); console.log("Say " + fs.readFileSync("other.txt", "utf8")); process.stdout.write(fs.readFileSync(0))' });
const cases = list().cases.map(item => ({ ...item, given: { pr: 7 } }));
commit('o/lists', { 'agent-cases/lead.json': list({ ...render, cases }) });
// Under Node, render scripts call this Node binary directly so a broken node shim in PATH cannot fail them.
fs.writeFileSync(path.join(bin, 'node'), '#!/bin/sh\necho "mise ERROR" >&2; exit 99\n', { mode: 0o755 });
const { jobs } = await planCases({ repo: 'o/rules', base, head });
fs.rmSync(path.join(bin, 'node'));
assert.equal(jobs[0].prompt, 'Say carry on\n'); assert.equal(jobs[1].prompt, 'Say compare\n' + JSON.stringify({ pr: 7 }));
assert(cases[0].right);
// It is code that nobody merged yet. A version that cannot be made is named and compared with nothing.
const mark = path.join(tmpRoot, 'mark');
for (const [code, why] of [['process.exit(3)', 'exit 3'], [`require("fs").writeFileSync(${JSON.stringify(mark)}, "x")`, 'failed'], [`require("child_process").execSync("touch ${mark}")`, 'failed'], [`console.log(require("fs").readFileSync("${tmpRoot}/gitconfig", "utf8"))`, 'failed']]) {
  const broken = await planCases({ repo: 'o/rules', base, head: commit('o/rules', { 'render.cjs': code }) });
  eq(broken.jobs, []); has(broken.problems.join(), why);
}
assert(!fs.existsSync(mark));
""")

    def test_off_stops_every_start_and_on_starts_them_again(self):
        self.scenario(r"""
commit('o/lists', { 'agent-cases/lead.json': list() }); commit('o/rules', { 'lead.md': 'Wait.' });
switchCases(false);
await assert.rejects(startCases({ key: 'k', why: 'command' }), /switched off/);
switchCases(true);
assert((await startCases({ key: 'k', why: 'command' }).catch(error => ({ plan: String(error) }))).plan);
""")

    def test_a_commit_that_is_only_in_a_checkout_can_be_compared(self):
        self.scenario(r"""
const old = commit('o/rules', { 'lead.md': 'Say a' });
commit('o/lists', { 'agent-cases/lead.json': list() });
const checkout = path.join(tmpRoot, 'checkout');
execFileSync('git', ['clone', '-q', path.join(remotes, 'o/rules.git'), checkout]);
fs.writeFileSync(path.join(checkout, 'lead.md'), 'Say compare'); git(checkout, 'commit', '-qam', 'here only');
const ask = { repo: 'o/rules', base: old, head: git(checkout, 'rev-parse', 'HEAD') };
has((await planCases(ask)).problems.join(), 'lead: git');
standIn('t3', `printf '%s\\n' "$@" > '${path.join(tmpRoot, 'started')}'; echo '{"runId":"r1"}'`);
assert.equal((await startCases({ ...ask, checkout, key: 'k1', why: 'command' })).run, 'r1');
const args = fs.readFileSync(path.join(tmpRoot, 'started'), 'utf8').trim().split('\n');
eq(args.slice(0, 5), ['workflow', 'start', 'agent-cases', '--key', 'k1']);
// The run does not need the checkout any more.
fs.rmSync(checkout, { recursive: true });
await start(JSON.parse(args.at(-1)));
has(last().text, 'lead, board, claude-sonnet-5-5 high: 0 of 3 right before, 3 of 3 right now');
""")

    def test_a_list_that_cannot_be_used_is_named_and_the_others_run(self):
        self.scenario(r"""
commit('o/rules', { 'lead.md': 'Say compare' });
const [bad, control] = list().cases;
commit('o/lists', { 'agent-cases/good.json': list(), 'agent-cases/a.json': list({ cases: [bad] }), 'agent-cases/b.json': list({ speed: 1 }), 'agent-cases/c.json': list({ cases: [{ ...bad, why: 'x' }, control] }),
  'agent-cases/d.json': list({ model: 'reviewers.nobody', agent: 'd' }), 'agent-cases/notes.md': 'no list' });
config('o/lists', 'o/gone');
const { jobs, problems } = await planCases({});
eq([...new Set(jobs.map(job => job.agent))], ['lead']);
assert.equal(problems.length, 5);
has(problems.join('\n'), 'o/lists agent-cases/a.json: At least one case needs control: true', 'b.json: The list has an unknown field: speed', 'c.json: A case has an unknown field: why', 'd: seat-models knows no seat reviewers.nobody', 'o/gone: git clone');
const { workflowLogPath } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const resultRows = () => fs.readFileSync(workflowLogPath(), 'utf8').trim().split('\n').map(JSON.parse).filter(r => r.workflow === 'agent-cases' && r.stage === 'result');
const partial = await start();
assert.equal(partial.result.outcome, 'incomplete');
assert.equal(resultRows().at(-1).outcome, 'incomplete');
has(last().text, '[agent-cases, main] incomplete', 'Not tried: o/lists agent-cases/a.json');
// When every list fails and no case is tried, the run ends failed, not done.
commit('o/lists', { 'agent-cases/good.json': list({ render: 'broken.cjs', instructions: null, cases: list().cases.map(item => ({ ...item, given: {} })) }) });
commit('o/rules', { 'broken.cjs': 'process.exit(4)' });
const none = await start({ agent: 'lead' });
assert.equal(none.result.outcome, 'failed');
assert.equal(resultRows().at(-1).outcome, 'failed');
has(last().text, '[agent-cases, main] failed', 'Not tried: lead:', 'exit 4');
// The plan itself can fail. That is told too.
fs.rmSync(path.join(scratchHome, '.config/agent-harness/agent-cases.json'));
assert.equal((await start()).result.outcome, 'failed'); assert.equal(resultRows().at(-1).outcome, 'failed'); has(last().text, '[agent-cases, main] failed', 'ENOENT');
""")


if __name__ == "__main__":
    unittest.main()
