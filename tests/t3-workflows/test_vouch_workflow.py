"""Run the workflow and installed-form CLI against real files. Reviewers' replies and allowance choices are scripted."""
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
process.env.SEAT_MODELS_PATH = seatFile(m => m);
const meter = path.join(scratchHome, '.local/share/steward-checks/allowance-check.ts');
fs.mkdirSync(path.dirname(meter), {recursive:true});
const select = choice => fs.writeFileSync(meter, `if (process.argv[2] !== '--review' || !process.argv[3]) process.exit(1);
console.log(JSON.stringify(${JSON.stringify(choice)}));`);
select({accounts:['codex','antigravity','claudeAgent']});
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

    def test_page_uses_the_funded_pair_and_requires_both(self):
        self.replay(r"""
select({accounts:['codex','antigravity']});
const pair = await submit();
same(pair.calls.map(c => c.name), ['review-neon','review-astra'], 'funded pair with writer family');
same([pair.result.passed,verify().sign_off], [true,true], 'both readers signed');
fs.appendFileSync(file, 'Edited.\n');
script.fails = name => name.includes('neon') ? 'the agent could not be started: no such model' : null;
const missed = await submit();
same([missed.result.passed,verify().sign_off], [false,false], 'one finished reader cannot sign');
script.fails = () => null;
select({accounts:['codex','claudeAgent']});
const replacement = await submit();
same(replacement.calls.map(c => c.name), ['review-opus','review-astra'], 'Claude fills in');
same(replacement.result.passed,true,'replacement read');
""")

    def test_fallback_reviewer_steps_in_when_chosen_reviewer_fails(self):
        self.replay(r"""
fs.writeFileSync(meter, `
if (process.argv[2] !== '--review' || !process.argv[3]) process.exit(1);
const excluded = process.argv.includes('--exclude') ? process.argv[process.argv.indexOf('--exclude') + 1] : '';
if (excluded === 'antigravity') console.log(JSON.stringify({accounts:['codex','claudeAgent']}));
else console.log(JSON.stringify({accounts:['codex','antigravity']}));
`);
script.fails = name => name.includes('neon') ? 'the agent could not be started: no such model' : null;
const r = await submit();
same(r.calls.map(c => c.name), ['review-neon', 'retry-neon', 'review-astra', 'fallback-opus'], 'opus steps in for failed neon');
same([r.result.passed, verify().sign_off], [true, true], 'fallback pair signs off');
// A reviewer that finishes with an unreadable reply (not cutShort) must NOT be replaced by fallback.
fs.appendFileSync(file, 'Updated.\n');
script.fails = name => name.includes('neon') ? 'schema mismatch: missing findings field' : null;
const unreadable = await submit();
same(unreadable.calls.map(c => c.name), ['review-neon', 'review-astra'], 'unreadable reply is not replaced');
same([unreadable.result.passed, verify().sign_off], [false, false], 'unreadable reply blocks sign-off');
""")

    def test_google_cleanup_after_a_saved_document_review(self):
        self.replay(r"""
const settled=()=>t3Calls().filter(c=>c.args[1]==='settle').map(c=>c.args[2]);
script.reply=name=>name==='review-neon'?{...pass(),unread:['missing section']}:pass();
same((await submit()).result.outcome,'reviewer-failed','unfinished answer');
same(settled(),[],'leave unfinished review open');
script.reply=()=>pass();
script.fails=name=>name==='review-neon'?'the agent could not be started: no such model':null;
setSendMode('fail');
const retry=await submit();
same([retry.result.passed,verify().sign_off,settled().length],[true,true,1],'only the completed retry settles');
if(!retry.result.summary.includes('Retry with t3 thread settle '+settled()[0])) fail(retry.result.summary);
""")

    def test_google_replacement_settles_after_a_blocking_verdict(self):
        self.replay(r"""
fs.writeFileSync(meter, `
const replacement = process.argv.includes('--exclude');
console.log(JSON.stringify({accounts:['codex',replacement?'antigravity':'claudeAgent']}));`);
script.fails=name=>name.includes('opus')?'the agent could not be started: no such model':null;
script.reply=name=>name==='fallback-neon'?pass(risk):pass();
const {result,calls}=await submit();
same(calls.at(-1).name,'fallback-neon','Google stepped in');
same(result.outcome,'blocked','the finding still blocks');
same(stepNames.filter(s=>['record','settle-neon','verify'].includes(s)),['record','settle-neon','verify'],'release before sign-off');
same(t3Calls().filter(c=>c.args[1]==='settle').length,1,'settled the replacement');
""")

    def test_no_pair_stops_before_review(self):
        self.replay(r"""
const signed = await submit();
same([signed.result.passed, verify().sign_off], [true, true], 'signed first');
const extra = path.join(tmpRoot, 'extra.md');
fs.writeFileSync(extra, 'Extra evidence.\n');
for (const choice of [{accounts:['codex']}, {accounts:['codex','codex']}, {reason:'Wait for weekly allowance readings'}]) {
  select(choice);
  const r = await submit({sources: [source, extra], instructions: 'Check extra evidence'});
  same([r.calls.length, r.result.passed, verify().sign_off], [0, false, false], 'no pair clears prior sign-off');
  if (choice.reason && !r.result.summary.includes(choice.reason)) fail(r.result.summary);
}
fs.writeFileSync(meter, 'process.exit(1);\n');
const broken = await submit({sources: [source, extra]});
same([broken.calls.length, broken.result.passed, verify().sign_off], [0, false, false], 'meter error clears prior sign-off');
""")

    def test_every_configured_reviewer_reads_whoever_wrote_the_page(self):
        self.replay(r"""
for (const writer of ['opus', 'gpt-6.3-astra', 'planner (opus 5.5)', 'an unknown writer']) {
  const r = await submit({writer});
  same(r.calls.map(c => [c.name, c.opts.model.model]),
    [['review-opus','claude-opus-5-6'], ['review-neon','gemini-4-neon'], ['review-astra','gpt-6.3-astra']], writer);
  same(allCalls.at(-1), {n:3,concurrency:'unbounded'}, 'parallel');
  same([r.result.passed, logged().reviewers], [true, 3], 'signed');
}
""")

    def test_every_reviewer_is_asked_for_everything_in_one_reading(self):
        self.replay(r"""
const r = await submit();
same(r.calls.map(c => c.opts.brief.split('\n').filter(line => line.startsWith('Report everything you can find in this one reading')).length), [1,1,1], 'asked');
const plan = /plan or a design, ask these first, in this order: Does it give the owner what the request asks for[?] Is there a simpler way to the same result[?] What in it could lose data or break something[?]/;
same(r.calls.map(c => plan.test(c.opts.brief)), [true,true,true], 'the questions for a plan');
for (const c of r.calls) if (!/^Job: (as \S+ at \d{4}-\d\d-\d\dT[\d:.]+Z|checks)$/.test(c.opts.brief.split('\n')[1])) fail('no job line: ' + c.opts.brief.split('\n')[1]);
""")

    def test_only_the_claude_reviewer_leaves_plan_mode(self):
        self.replay(r"""
script.fails = name => name === 'review-opus' ? "the agent's turn was cut short: lost" : null;
const r = await submit();
same(r.calls.map(c => [c.name, c.opts.interactionMode]),
  [['review-opus','default'], ['retry-opus','default'], ['review-neon','plan'], ['review-astra','plan']], 'mode');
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
  fs.writeFileSync(file, report + finding.kind + '.\n');
  script.reply = n => n === name ? pass(finding) : pass(clumsy);
  const {result} = await submit();
  same([result.passed,result.outcome,result.rounds,result.verifyExit], [false,'blocked',1,1], finding.kind);
  same([verify().sign_off,verify().failed], [false,[failed]], 'not signed off');
  if (!result.summary.includes('Misleads: ' + finding.misleads)) fail(result.summary);
  same([logged().checks,logged().notes], [[finding.kind],2], 'logged');
  script.reply = () => pass();
  const again = await submit();
  same([again.calls.length,again.result.outcome,again.result.rounds,logged().checks], [0,'check-failed',0,['already-failed']], 'the same text is not read again');
  if (!again.result.summary.includes(finding.detail)) fail(again.result.summary);
}
""")

    def test_a_reviewer_cut_short_is_asked_once_more(self):
        self.replay(r"""
const names = r => r.calls.map(c => c.name);
script.failsWithThread = () => true;
for (const reason of ["the agent's turn was stopped: it was not done after 1200s", 'the agent could not be started: no such model']) {
  script.fails = name => name === 'review-neon' ? reason : null;
  const r = await submit();
  same(names(r), ['review-opus','review-neon','retry-neon','review-astra'], 'one fresh thread more');
  same([r.result.passed,verify().sign_off,logged().round,logged().failures], [true,true,1,[{reviewer:'neon',reason}]], 'the retry signs off');
  if (!r.result.summary.includes('Asked again: neon, ' + reason + ' (first thread thr-')) fail('the thread that was cut short is named: ' + r.result.summary);
}
fs.appendFileSync(file, 'Edited.\n');
script.fails = name => name.endsWith('-neon') ? "the agent's turn was cut short: lost" : null;
const lost = await submit();
same([lost.result.passed,lost.result.outcome,lost.result.rounds,logged().round,logged().failures.length,verify().sign_off], [false,'reviewer-failed',0,0,2,false], 'cut short twice');
script.reply = () => pass(risk);
const {result} = await submit();
same([result.passed,result.outcome,result.rounds,verify().sign_off], [false,'blocked',1,false], 'the others found something');
same(result.findings.map(f => [f.kind,f.reviewer]), [['hidden-risk','opus'],['hidden-risk','astra'],['reviewer-failed','neon']], 'names the reviewer and keeps what the others found');
""")

    def test_only_a_turn_that_never_ran_to_its_end_is_repeated(self):
        self.replay(r"""
const {cutShort} = loadScenarioTs(path.join(wfDir, 'vouch.ts'));
for (const [reply, again] of [[{outcome:'done'}, false], [{outcome:'failed'}, false], [{outcome:'failed', reason:"the agent's turn was stopped: x"}, true],
    [{outcome:'failed', reason:"the agent's turn was cut short: x"}, true], [{outcome:'failed', reason:'the agent could not be started: x'}, true],
    [{outcome:'failed', reason:"the agent's result did not fit: the agent's turn was"}, false],
    [{outcome:'failed', reason:'the agent did not return a result: its turn ended with none accepted'}, false]])
  same(cutShort(reply), again, JSON.stringify(reply));
""")

    def test_a_reply_in_the_wrong_form_stops_the_page(self):
        self.replay(r"""
const {misleads, ...unexplained} = risk;
const full = (...findings) => ({...pass(...findings)});
// Made afresh for each text, because a reply names the digest of the text it is about.
const refused = () => ({
  'a risk nested in a note': full({...clumsy, more:risk}), 'a risk outside the list': {...full(clumsy), risks:[risk]},
  'a note that misleads': full({...clumsy, misleads:'Buys runners'}), 'a risk that does not say how it misleads': full(unexplained),
  'a risk of an unknown kind': full({...risk, kind:'omission'}), 'a note with no kind': full({section:'3', detail:'Clumsy'}),
  'a risk that is not in a list': {...full(), findings:risk}, 'a risk with a number as its section': full({...risk, section:3}),
  'no digest': {unread:[], findings:[risk]}, 'JSON inside a string': JSON.stringify(full(risk)), 'a bare list': [risk], 'plain text': 'No undo', 'nothing': null,
});
const blank = () => ({
  'a blank detail': full({...risk, detail:' '}), 'a blank misleads': full({...risk, misleads:''}), 'a note with a blank section': full({...clumsy, section:''}),
});
const partial = () => ({'the wrong digest': {...full(clumsy), file_sha256:'x'}, 'something it could not read': {...full(), unread:['Existing parallelism omitted']}});
for (const [cases, outcome] of [[refused, 'blocked'], [blank, 'blocked'], [partial, 'reviewer-failed']]) for (const what of Object.keys(cases())) {
  fs.writeFileSync(file, report + what + '\n');
  const reply = cases()[what];
  script.reply = name => name === 'review-neon' ? reply : pass(clumsy);
  const {calls, result} = await submit();
  same([calls.length,result.passed,result.outcome,result.rounds,verify().sign_off], [3,false,outcome,outcome === 'blocked' ? 1 : 0,false], what);
  const [stop, ...more] = result.findings.filter(f => f.kind !== 'note');
  same([stop.kind,stop.reviewer,more], [outcome === 'blocked' ? 'unreadable-reply' : 'reviewer-failed','neon',[]], what);
  if (cases === blank) same(JSON.parse(stop.detail.slice(stop.detail.indexOf('): ') + 3)), reply, 'the reply itself');
  else if (!stop.detail.includes('thread thr-')) fail(what + ': ' + stop.detail);
  script.reply = () => pass();
  const again = await submit();
  same([again.calls.length,again.result.passed,again.result.cached], [3,true,[]], what + ': the same page is read again in full, and this time everything was readable');
}
""")

    def test_a_finding_outlives_evidence_that_changed_during_the_review(self):
        self.replay(r"""
const evidence = fs.readFileSync(source, 'utf8');
script.reply = name => { if (name === 'review-astra') fs.appendFileSync(source, 'more\n'); return name === 'review-opus' ? pass(risk) : pass(); };
const {result} = await submit();
same([result.passed,result.outcome,result.rounds,verify().sign_off], [false,'blocked',1,false], 'found, then changed');
same(result.findings.map(f => f.kind), ['hidden-risk','workflow'], 'says both');
script.reply = () => pass();
same((await submit()).result.passed, true, 'new evidence is a new page');
fs.writeFileSync(source, evidence);
same([verify().sign_off,(await submit()).calls.length], [false,0], 'the finding holds for the old evidence');
""")

    def test_reviewer_names_cannot_clash_with_a_retry(self):
        self.replay(r"""
process.env.SEAT_MODELS_PATH = seatFile(m => { m.reviewers[0].name = 'neon-retry'; m.reviewers[2].name = 'retry-neon'; });
script.fails = name => name.startsWith('review-') ? "the agent's turn was stopped: timeout" : null;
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
script.reply = name => name === 'review-neon' ? pass({...clumsy, section:' '}) : pass();
same((await submit()).result.outcome, 'blocked', 'stopped by a reply nobody can read');
""")

    def test_ten_signed_off_pages_with_too_many_rounds_are_reported(self):
        self.replay(r"""
fs.mkdirSync(path.dirname(log), {recursive: true});
const row = (round, passed = true, utc = '2026-12-25T08:00:00.000Z') => JSON.stringify({utc, action: 'workflow', passed, round});
const three = Array(8).fill(3);
const noise = [row(9, false), row(0), row(11, true, '2026-12-22T22:02:31.930Z'), 'not json', 'null', JSON.stringify({action: 'verify', outcome: 'pass'})];
const pages = [
  [[...three, 6], true, 'ten pages, 31 rounds'],
  [[...three, 5], false, 'ten pages, 30 rounds'],
  [[...three.slice(1), 20], false, 'nine pages'],
  [[50, ...three, 5], false, 'an older page does not count'],
];
const plans = Array(3).fill(JSON.stringify({utc: '2026-12-25T09:00:00.000Z', action: 'workflow', passed: true, plan: true, round: 1}));
for (const [rounds, says, what] of pages) {
  fs.writeFileSync(log, [...rounds.map(n => row(n)), ...plans, ...noise].join('\n') + '\n');
  const {result} = await submit();
  same([result.passed, JSON.parse(fs.readFileSync(log, 'utf8').trim().split('\n').at(-1)).round], [true, 1], what);
  const line = 'The last ten signed-off pages took 3.1 rounds on average, more than 3: tell the owner through the coordinator, with a proposal.\n';
  same(result.summary, (says ? line : '') + 'Signed off ' + file, what);
  same(sends().at(-1).stdin.includes(line.trim()), says, 'sent to the lead: ' + what);
}
fs.writeFileSync(log, Array(10).fill(row(9)).join('\n') + '\n');
same((await submit({plan: true})).result.summary, 'Signed off ' + file, 'a plan says nothing about the average');
same(logged().plan, true, 'the log tells a plan from a page');
script.reply = () => pass(risk);
same((await submit({scope: 'other'})).result.summary.startsWith(file), true, 'a page that did not pass says nothing');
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
