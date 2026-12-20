"""Run the workflow and installed-form CLI against real files. Only judge replies are scripted."""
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
const pass = () => ({ verdict: 'pass', file_sha256: digest(), cleared: ['1', '3'], sources: [source], findings: [] });
script.reply = pass;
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

    def test_exclude_writer_by_name_model_or_family_without_matching_substrings(self):
        self.replay(r"""
const [opus,neon] = seatModels.reviewers;
for (const writer of [' OPUS ', opus.model, 'anthropic/CLAUDE-SONNET-5-5', 'claude',
                      'lead', 'coordinator', 'builder', 'foo (opus 5.5)', 'trust 2.2 planner (opus 5.5)']) {
  const r = await submit({writer});
  same(r.calls.map(c => c.opts.model.model), [neon.model,neon.model], 'independent reader threads');
  same(r.result.passed, true, 'valid review');
}
fs.appendFileSync(file, 'Changed.\n');
const main = await submit({writer:'main'});
same(main.calls.map(c => c.opts.model.model), [opus.model,opus.model], 'main uses Gemini');
same(main.result.passed, true, 'main sign-off');
fs.appendFileSync(file, 'Another edit.\n');
const r = await submit({writer:'opusdoc', writerModel:'openai/gpt-6.3-astra'});
same(r.calls.map(c => c.opts.model.model), [opus.model,neon.model], 'explicit writer model');
same(r.result.passed, true, 'unrelated name');
for (const writer of ['opusdoc', 'unknown', 'author (opus and gemini)']) {
  const refused = await submit({writer});
  same([refused.calls.length,refused.result.passed,verify().sign_off], [0,false,false], 'unresolved author');
  if (!refused.result.summary.includes('writerModel')) fail('missing instructions to resolve writer');
}
""")

    def test_mechanical_errors_stop_before_models(self):
        self.replay(r"""
fs.writeFileSync(file, 'scripts/tier0-preflight.py:1\n');
const bad = await submit();
same([bad.calls.length, bad.result.rounds, bad.result.passed], [0,0,false], 'zero readers');
same(bad.result.findings.map(x => [x.check, x.line]), [['missing-path',1], ['source-omitted',1]], 'exact errors');
same(verify().sign_off, false, 'no sign-off');
same(fs.readFileSync(file,'utf8'), 'scripts/tier0-preflight.py:1\n', 'unchanged');
const rows = fs.readFileSync(log,'utf8').trim().split('\n').map(JSON.parse);
same(rows.filter(x => x.action === 'workflow').map(x => [x.rounds,x.outcome]), [[0,'check-failed']], 'logged');
""")

    def test_ci_speed_precision_and_recall_then_author_resubmits(self):
        self.replay(r"""
script.reply = name => ({...pass(), verdict: 'fail', cleared: ['1'], findings: [
  {section: '3', detail: name === 'precision' ? 'Headline contradicts the 5.3x gap' : 'Existing parallelism omitted'}]});
const bad = await submit();
same(bad.calls.map(c => c.name), ['precision','recall'], 'one fresh pair');
same(allCalls.at(-1), {n:2,concurrency:'unbounded'}, 'parallel');
same(bad.calls.map(c => c.opts.interactionMode), ['plan','plan'], 'read only');
same(bad.result.findings.map(f => f.detail), ['Headline contradicts the 5.3x gap','Existing parallelism omitted'], 'both findings survive');
same([bad.result.rounds,bad.result.verifyExit,verify().sign_off], [1,1,false], 'refused');
same(fs.readFileSync(file,'utf8'), report, 'no repairs');
const corrected = report.replace('The tests are not slower on CI.', 'Full suite 5.3x slower. Parallel runs already exist.');
fs.writeFileSync(file, corrected);
script.reply = (name, opts) => {
  if (!opts.brief.includes('Review sections: ["3"]')) fail('cached section was sent back for local review');
  return {...pass(), cleared: ['3']};
};
const good = await submit();
same([good.result.passed, good.result.cached, verify().sign_off], [true,['1'],true], 'author fix signed');
same(fs.readFileSync(file,'utf8'), corrected, 'still read-only');
const signOff = loadScenarioTs(path.join(harnessDir, 'workflow_clients/vouch-sign-off.ts'));
const {runCommand} = loadScenarioTs(path.join(harnessDir, 'agent_check/intent-check.ts'));
same(await signOff.vouchSignOff(runCommand, bin, file), true, 'actual sign-off client');
fs.appendFileSync(file, 'late edit');
same(await signOff.vouchSignOff(runCommand, bin, file), false, 'edited report');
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

    def test_malformed_incomplete_conflicting_or_failed_judge_cannot_sign(self):
        self.replay(r"""
for (const invalid of [{}, {file_sha256:'wrong'}, {sources:[]}, {cleared:[]}, {verdict:'fail'}]) {
  script.reply = name => name !== 'precision' ? pass() : !Object.keys(invalid).length ? {} : {...pass(), ...invalid};
  const r = await submit();
  same([r.result.passed,verify().sign_off,r.calls.length], [false,false,2], 'invalid reply');
}
script.reply = pass;
same((await submit()).result.passed, true, 'initial sign-off');
script.fails = name => name === 'recall' ? 'timeout' : null;
const failed = await submit({instructions:'changed'});
same([failed.result.passed,verify().sign_off,failed.result.findings[0].detail], [false,false,'timeout'], 'no stale pass');
""")

    def test_changed_during_review_and_journal_replay(self):
        self.replay(r"""
script.reply = name => {
  if (name === 'recall') fs.appendFileSync(source,'more evidence');
  return pass();
};
same((await submit()).result.passed, false, 'mid-review mutation');
same(verify().sign_off, false, 'stale sources refused');
script.reply = pass;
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

    def test_three_eligible_reviewers_all_run_in_parallel(self):
        self.replay(r"""
const [opus, neon] = seatModels.reviewers;
const third = { ...opus, name: 'third', label: 'Third Reviewer' };
const modelsPath = path.join(tmpRoot, 'three-reviewers.json');
const table = JSON.parse(fs.readFileSync(process.env.SEAT_MODELS_PATH, 'utf8'));
table.reviewers = [opus, neon, third];
fs.writeFileSync(modelsPath, JSON.stringify(table));
process.env.SEAT_MODELS_PATH = modelsPath;
script.reply = name => name === 'review-third'
  ? { ...pass(), verdict: 'fail', cleared: [], findings: [{ section: '3', detail: 'third reviewer caught omission' }] }
  : pass();
const blocked = await submit({ writer: 'opusdoc', writerModel: 'openai/gpt-6.3-astra' });
same(blocked.calls.map(c => c.name).sort(), ['precision', 'recall', 'review-third'], 'all three reviewers run');
same(allCalls.at(-1), { n: 3, concurrency: 'unbounded' }, 'parallel execution');
same([blocked.result.passed, verify().sign_off], [false, false], 'third reviewer failure blocks sign-off');
same(blocked.result.findings.map(f => f.detail), ['third reviewer caught omission'], 'finding preserved');
script.reply = pass;
const ok = await submit({ writer: 'opusdoc', writerModel: 'openai/gpt-6.3-astra', instructions: 'fixed' });
same(ok.calls.map(c => c.name).sort(), ['precision', 'recall', 'review-third'], 'all three run again');
same([ok.result.passed, verify().sign_off], [true, true], 'all three pass signs off');
""")


if __name__ == "__main__":
    unittest.main()
