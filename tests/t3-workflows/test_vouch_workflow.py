"""Run the workflow and installed-form CLI against real files. Only the reviewers' replies are scripted."""
import unittest

from harness_lib import run_harness

START = r"""
runScenario(async () => {
const bin = process.env.VOUCH_BIN = path.resolve(wfDir, '../../dot_local/bin/executable_vouch');
const log = process.env.VOUCH_LOG = path.join(tmpState, 'agent-ops/vouch.jsonl');
const file = path.join(tmpRoot, 'intent-2.2a.md');
const source = path.join(tmpRoot, 'evidence.md');
const project = '730d83a2-1058-4a12-a481-611a938243bc';
const payload = { name: 'audit', file, sources: [source], project, writer: 'astra', bar: 'shared', scope: 'all runs' };
const report = '# Evidence\nevidence.md:1\n# Conclusions\nThe tests are not slower on CI.\n';
fs.writeFileSync(file, report);
fs.writeFileSync(source, '392.8 s vs 73.8 s. Parallel runs already exist.\n');
const digest = () => require('node:crypto').createHash('sha256').update(fs.readFileSync(file)).digest('hex');
function verify() {
  const r = require('node:child_process').spawnSync(bin, ['verify', '--json', file], {encoding: 'utf8'});
  return JSON.parse(r.stdout);
}
const submit = (overrides = {}) => runAsync('vouch', {...payload, ...overrides});
const pass = (...findings) => ({ file_sha256: digest(), unread: [], findings });
script.reply = () => pass();
const NAMES = ['opus', 'neon', 'astra'];
process.env.SEAT_MODELS_PATH = seatFile(m => m.reviewers.push({...m.reviewers[1], name: 'astra', label: 'Astra', instanceId: 'codex', model: 'gpt-6.3-astra', options: [{id: 'reasoningEffort', value: 'high'}]}));
const risk = {kind: 'hidden-risk', section: '3', detail: 'Existing parallelism omitted', misleads: 'Would buy runners that are not needed'};
const falseClaim = {kind: 'false-claim', section: '3', detail: 'Headline contradicts the 5.3x gap', misleads: 'Thinks CI is as fast'};
const clumsy = {kind: 'note', section: '3', detail: 'Clumsy sentence'};
// The last workflow row of vouch.jsonl.
const logged = () => fs.readFileSync(log,'utf8').trim().split('\n').map(JSON.parse).filter(x => x.action === 'workflow').at(-1);
"""
END = """
console.log(JSON.stringify({ok: true}));
});
"""


class VouchWorkflow(unittest.TestCase):
    def replay(self, body):
        self.assertEqual(run_harness(self._testMethodName, START + body + END), {"ok": True})

    def test_scope_and_explicit_sources_required_before_review(self):
        self.replay(r"""
for (const missing of [{sources:undefined}, {sources:[]}, {sources:[' ']}, {sources:[],contextPaths:source},
                       {scope:undefined}, {scope:' '}, {writer:' '}]) {
  const r = await submit(missing);
  same([r.calls.length,r.result.passed,r.result.outcome], [0,false,'check-failed'], 'missing submission inputs');
}
""")

    def test_every_configured_reviewer_reads_whoever_wrote_the_page(self):
        self.replay(r"""
for (const writer of ['opus', 'gpt-6.3-astra', 'planner (opus 5.5)', 'an unknown writer']) {
  const r = await submit({writer});
  same(r.calls.map(c => [c.name, c.opts.model.model]),
    [['review-opus','claude-opus-5-5'], ['review-neon','gemini-4-neon'], ['review-astra','gpt-6.3-astra']], writer);
  same(allCalls.at(-1), {n:3,concurrency:'unbounded'}, 'parallel');
  same(r.calls.map(c => c.opts.interactionMode), ['plan','plan','plan'], 'read only');
  same([r.result.passed, logged().reviewers], [true, 3], 'signed');
}
""")

    def test_a_page_with_only_notes_signs_off_and_lists_them(self):
        self.replay(r"""
script.reply = () => pass(clumsy);
const {result} = await submit();
same([result.passed,result.outcome,verify().sign_off], [true,'passed',true], 'a clumsy sentence passes');
same(result.findings, NAMES.map(reviewer => ({...clumsy, reviewer, line: 3, column: 0})), 'notes listed');
if (!result.summary.startsWith('Signed off ') || !result.summary.includes('Clumsy sentence')) fail(result.summary);
const row = logged();
same([row.notes,row.checks,row.round,row.failures,row.error], [3,[],1,[],undefined], 'logged');
same(row.page, require('node:crypto').createHash('sha256').update(file).digest('hex').slice(0,12), 'page');
""")

    def test_one_reviewer_finding_something_misleading_blocks(self):
        self.replay(r"""
for (const [name, finding, failed] of [['review-astra', risk, 'recall'], ['review-opus', falseClaim, 'precision']]) {
  script.reply = n => n === name ? pass(finding) : pass(clumsy);
  const {result} = await submit();
  same([result.passed,result.outcome,result.rounds,result.verifyExit], [false,'blocked',1,1], finding.kind);
  same([verify().sign_off,verify().failed], [false,[failed]], 'not signed off');
  if (!result.summary.includes('Misleads: ' + finding.misleads)) fail(result.summary);
  same([logged().checks,logged().notes], [[finding.kind],2], 'logged');
}
""")

    def test_a_reviewer_that_does_not_finish_is_asked_once_more(self):
        self.replay(r"""
const broken = [[{}, 'Read other bytes'], ['All good', 'Read other bytes'], [null, 'Read other bytes'], [{...pass(), file_sha256:'wrong'}, 'Read other bytes'],
                [{...pass(), unread:[source]}, 'Could not read ["' + source], [{...pass(), unread:undefined}, 'Could not read'], [{...pass(), findings:undefined}, 'no list of findings']];
const why = () => logged().failures.map(f => f.reviewer);
for (const [reply, reason] of broken) {
  script.reply = name => name === 'review-neon' ? reply : pass();
  const r = await submit();
  same(r.calls.map(c => c.name), ['review-opus','review-neon','retry-neon','review-astra'], 'one fresh thread more');
  same([r.result.passed,verify().sign_off,why()], [true,true,['neon']], 'the retry signs off');
  if (!logged().failures[0].reason.includes(reason)) fail(JSON.stringify(logged()));
}
fs.appendFileSync(file, 'Edited.\n');
for (const [reply] of broken) {
  script.reply = name => name.endsWith('-neon') ? reply : pass(risk);
  const r = await submit();
  same([r.calls.length,r.result.passed,r.result.outcome,r.result.rounds,verify().sign_off], [4,false,'reviewer-failed',0,false], 'failed twice');
  same(r.result.findings.filter(f => f.kind !== 'note').map(f => [f.kind,f.reviewer]),
    [['hidden-risk','opus'],['reviewer-failed','neon'],['hidden-risk','astra']], 'names the reviewer');
}
script.reply = () => pass();
script.fails = name => name.endsWith('-astra') ? 'timeout' : null;
const {result} = await submit();
same([result.outcome,result.findings[0].detail,verify().sign_off], ['reviewer-failed','Failed twice. timeout',false], 'reason');
same(logged().failures, [{reviewer:'astra',reason:'timeout'},{reviewer:'astra',reason:'timeout'}], 'the log names who failed and why');
script.fails = () => null;
same([(await submit()).result.passed,logged().round,logged().failures], [true,1,[]], 'none of these was a round on the page');
""")

    def test_a_retry_adds_to_what_the_first_reply_found(self):
        self.replay(r"""
script.reply = name => name === 'review-neon' ? {...pass(risk, clumsy), unread:[source]} : pass();
const {result} = await submit();
same([result.passed,result.outcome,verify().failed], [false,'blocked',['recall']], 'the retry found nothing');
same(result.findings.map(f => [f.kind,f.reviewer]), [['hidden-risk','neon'],['note','neon']], 'both listed');
script.reply = name => name === 'review-neon' ? {...pass(clumsy), unread:[source]} : pass();
const noted = await submit();
same([noted.result.passed,noted.result.findings.map(f => f.kind),logged().notes], [true,['note'],1], 'a note from the first try is listed and does not block');
script.reply = name => name === 'review-neon' ? {...pass(risk), file_sha256:'wrong'} : pass();
same((await submit()).result.passed, true, 'a finding on other bytes does not count');
""")

    def test_a_badly_filled_finding_never_loses_a_risk(self):
        self.replay(r"""
const {misleads, ...unexplained} = risk;
const {section, ...unplaced} = clumsy;
const cases = {
  'a risk next to a note on an unknown section': [risk, {...clumsy, section:'99'}],
  'a risk next to a note with no section': [risk, unplaced],
  'a risk next to a note with a number as its section': [risk, {...clumsy, section:3}],
  'a risk next to something that is not a finding': [risk, 'Clumsy sentence', null],
  'a risk on an unknown section': [{...risk, section:'99'}],
  'a risk of an unknown kind': [{...risk, kind:'omission'}],
  'a risk that does not say how it misleads': [unexplained],
  'a risk with blank texts': [{...risk, detail:' ', misleads:' '}],
};
for (const [what, findings] of Object.entries(cases)) {
  script.reply = name => name === 'review-neon' ? pass(...findings) : pass();
  const {result} = await submit();
  same([result.passed,result.outcome,verify().failed], [false,'blocked',['recall']], what);
}
for (const lost of [{unread:undefined}, {file_sha256:undefined}, {unread:'nothing'}, {findings:risk}]) {
  script.reply = name => name === 'review-neon' ? {...pass(risk), ...lost} : pass();
  const {calls, result} = await submit();
  same([calls.length,result.passed,result.outcome], [4,false,'blocked'], 'a clean retry does not erase the risk: ' + JSON.stringify(lost));
}
for (const [note, at] of [[{...clumsy, section:'constructor', misleads:'nothing'}, 'global'], [unplaced, 'global'], [{...clumsy, section:3}, '3']]) {
  script.reply = name => name === 'review-neon' ? pass(note) : pass();
  const {calls, result} = await submit();
  same([calls.length,result.passed,result.findings.map(f => [f.kind,f.section])], [3,true,[['note',at]]], 'a note stays a note');
}
""")

    def test_reading_a_reply_is_a_plain_function(self):
        self.replay(r"""
const {incomplete, findingsOf} = loadScenarioTs(path.join(wfDir, 'vouch.ts'));
const receipt = {sha256:'fp', sections:{'1':'a','3':'b'}};
const done = value => ({outcome:'done', value});
const full = {file_sha256:'fp', unread:[], findings:[]};
same(incomplete(done(full), receipt), '', 'complete');
same(incomplete({outcome:'failed', reason:'timeout'}, receipt), 'timeout', 'failed');
for (const value of [undefined, null, 'text', 7, [], {...full, file_sha256:7}, {...full, unread:['a.md']}, {...full, unread:{}}, {...full, findings:null}])
  if (!incomplete(done(value), receipt)) fail('complete: ' + JSON.stringify(value));
const read = (findings, more) => findingsOf(done({...full, findings, ...more}), receipt);
const unsaid = 'The reviewer did not say';
same(read([risk, {kind:'Note', section:1, detail:'x', misleads:'y'}]), [risk, {kind:'note', section:'1', detail:'x'}], 'kept in order');
same(read([{kind:'omission', section:3, detail:7}, 'No undo', null, {}]), [
  {kind:'hidden-risk', section:'3', detail:'7', misleads:unsaid}, {kind:'hidden-risk', section:'global', detail:'No undo', misleads:unsaid},
  {kind:'hidden-risk', section:'global', detail:'null', misleads:unsaid}, {kind:'hidden-risk', section:'global', detail:'{}', misleads:unsaid}], 'not marked as a note');
same([read(risk), read([risk], {file_sha256:undefined}), read([risk], {file_sha256:'other'}), read(undefined)], [[risk],[risk],[],[]], 'other bytes say nothing');
for (const reply of [{outcome:'failed'}, done(null), done('text')]) same(findingsOf(reply, receipt), [], 'nothing found');
""")

    def test_reviewer_names_cannot_clash_with_a_retry(self):
        self.replay(r"""
process.env.SEAT_MODELS_PATH = seatFile(m => ['neon-retry', 'retry-neon'].forEach(name => m.reviewers.push({...m.reviewers[1], name})));
script.fails = name => name.startsWith('review-') ? 'timeout' : null;
const {calls, result} = await submit();
same([new Set(calls.map(c => c.name)).size,result.passed], [2 * logged().reviewers,true], 'every try has its own name');
""")

    def test_mechanical_errors_stop_before_models(self):
        self.replay(r"""
fs.writeFileSync(file, 'scripts/tier0-preflight.py:1\n');
const bad = await submit();
same([bad.calls.length, bad.result.rounds, bad.result.passed], [0,0,false], 'zero readers');
same(bad.result.findings.map(x => [x.kind, x.line]), [['missing-path',1], ['source-omitted',1]], 'exact errors');
same(verify().sign_off, false, 'no sign-off');
same(fs.readFileSync(file,'utf8'), 'scripts/tier0-preflight.py:1\n', 'unchanged');
same([logged().rounds,logged().round,logged().outcome], [0,0,'check-failed'], 'logged');
await submit({scope:' '});
same(logged().error, 'Supply a writer, non-empty sources and a scope for sign-off', 'the log says why it stopped');
""")

    def test_the_author_resubmits_until_nothing_misleads(self):
        self.replay(r"""
const texts = [report, report + 'Edited.\n', report.replace('The tests are not slower on CI.', 'Full suite 5.3x slower. Parallel runs already exist.')];
const rounds = [];
for (const [i, text] of texts.entries()) {
  fs.writeFileSync(file, text);
  script.reply = (name, opts) => {
    if (i && !opts.brief.includes('Review sections: ["3"]')) fail('cached section was sent back for local review');
    return i < 2 && name === 'review-neon' ? pass(risk) : pass();
  };
  const {result} = await submit();
  same([result.passed,result.cached], [i === 2, i ? ['1'] : []], `round ${i + 1}`);
  same(fs.readFileSync(file,'utf8'), text, 'the page is never edited');
  rounds.push(logged().round);
}
same(rounds, [1,2,3], 'fail, fail, pass');
const signOff = loadScenarioTs(path.join(harnessDir, 'workflow_clients/vouch-sign-off.ts'));
const {runCommand} = loadScenarioTs(path.join(harnessDir, 'agent_check/intent-check.ts'));
same(await signOff.vouchSignOff(runCommand, bin, file), true, 'actual sign-off client');
fs.appendFileSync(file, 'late edit');
same(await signOff.vouchSignOff(runCommand, bin, file), false, 'edited report');
const contract = fs.readFileSync(path.resolve(wfDir, '../../dot_local/share/vouch/vouch/CONTRACT.md'), 'utf8');
const measure = /```\n(jq [\s\S]*?)\n```/.exec(contract)[1].replace('~/.local/state/agent-ops/vouch.jsonl', log);
fs.appendFileSync(log, 'torn\n{"action":"workflow","page":"old"}\n' + [['a',1],['b',1],['a',2],['a',1],['c',0]].map(([page,round]) =>
  JSON.stringify({action:'workflow',page,round})).join('\n') + '\n');
const out = require('node:child_process').execFileSync('sh', ['-c', measure], {encoding:'utf8'});
same(JSON.parse(out), {pages: 4, average_rounds: 1.75}, 'pages of 3, 1, 2 and 1 rounds; rows with no review are left out');
""")

    def test_source_and_scope_invalidate_all_sections(self):
        self.replay(r"""
same((await submit()).result.passed, true, 'initial');
same((await submit()).result.cached, ['1','3'], 'unchanged');
fs.appendFileSync(source, 'another constraint\n');
same(verify().sign_off, false, 'stale evidence at delivery');
const changed = await submit();
same([changed.result.cached,changed.result.passed], [[],true], 'source invalidation');
const scope = await submit({scope:'last run only'});
same([scope.result.cached,scope.result.passed], [[],true], 'scope invalidation');
fs.unlinkSync(source);
same(verify().sign_off, false, 'deleted source');
same((await submit()).calls.length, 0, 'no judges on unreadable evidence');
""")

    def test_a_later_failure_withdraws_the_sign_off(self):
        self.replay(r"""
same((await submit()).result.passed, true, 'initial sign-off');
script.fails = () => 'timeout';
same([(await submit({instructions:'changed'})).result.passed,verify().sign_off], [false,false], 'no stale pass');
""")

    def test_changed_during_review_and_journal_replay(self):
        self.replay(r"""
script.reply = name => {
  if (name === 'review-astra') fs.appendFileSync(source,'more evidence');
  return pass();
};
const changed = (await submit()).result;
same([changed.passed,changed.outcome,changed.rounds], [false,'check-failed',0], 'mid-review mutation');
same(verify().sign_off, false, 'stale sources refused');
script.reply = () => pass();
const first = await submit();
same(first.result.passed, true, 'fresh pass');
script.replayJournal = script.journal;
script.agentReplay = script.agentOutcomes;
const read = () => fs.readFileSync(path.join(tmpRoot,'.vouch/records.jsonl'),'utf8');
const before = read();
same((await submit()).result, first.result, 'journal replay');
same(read(), before, 'no duplicated checks');
""")

    def test_project_ids_are_local(self):
        self.replay(r"""
const {checkProjectId} = loadScenarioTs(path.join(wfDir, 'vouch.ts'));
const start = Date.now();
for (const id of [project, 'mcp:abc_1.2-3']) if (checkProjectId(id)) fail(id);
for (const id of ['chezmoi', 'dotfiles/chezmoi', '', '-flag']) if (!checkProjectId(id)) fail(id);
if (Date.now() - start >= 200) fail('project shape check was slow');
same((await submit({project:'chezmoi'})).calls.length, 0, 'refused before judging');
""")


if __name__ == "__main__":
    unittest.main()
