"""Run the native land definition in the repository workflow harness with isolated Git, T3 and service fixtures."""
from pathlib import Path
import unittest

from harness_lib import run_harness

SETUP = r"""
runScenario(async () => {
const assert = require("node:assert/strict");
const copy = (from, to) => { fs.mkdirSync(path.dirname(to), {recursive:true}); fs.copyFileSync(from, to); fs.chmodSync(to, 0o755); };
process.env.GIT_ALLOW_PROTOCOL='file';
const projectPath = newRepo();
const file = name => path.join(projectPath, name);
const command = (bin, ...args) => execFileSync(bin, args, { cwd: projectPath, encoding:'utf8' }).trim();
const git = (...args) => command("git", ...args);
const repo = landRepo;
git('remote','set-url','origin','https://github.com/'+repo+'.git');
const origin = path.join(tmpRoot, 'local.git');
git('clone','--quiet','--bare','.',origin);
git('config', 'url.' + origin + '.insteadOf', 'https://github.com/'+repo+'.git');
const base = git('rev-parse','HEAD');
function commit(branch, parent, files) {
  git('switch','-q','-c',branch,parent);
  for (const [name, body] of Object.entries(files)) fs.writeFileSync(file(name), body);
  git('add',...Object.keys(files)); git('commit','-qm',branch); git('push','-q','origin',branch);
  return git('rev-parse','HEAD');
}
const sources = {'price.py':"print('a b')\n", 'other':'second\n'};
const head = commit('price',base,sources);
const member = commit('additional',base,{'third':'third\n'});
const bin = path.join(scratchHome, '.local/bin');
const installed = path.join(scratchHome, '.local/share/agent-harness');
const ghDirForLand = path.join(tmpRoot, 'github-cli');
copy(path.join(repoRoot,'tests/t3-workflows/land_backend.py'),path.join(ghDirForLand,'gh'));
for (const name of ['t3','plane-item']) copy(path.join(repoRoot,'tests/t3-workflows/land_backend.py'),path.join(bin,name));
for (const name of ['comment-sync','change','land','public-text-check','ci-main-status','agent-refuse']) copy(path.join(repoRoot,'dot_local/bin/executable_'+name),path.join(bin,name));
for (const name of ['change','agent_check','design-principles.md']) fs.cpSync(path.join(harnessDir,name),path.join(installed,name),{recursive:true});
for (const name of ['hooks/pr_plane_key.py','seats/load-bars.ts','public-text-classes.json']) copy(path.join(harnessDir,name),path.join(installed,name));
copy(path.join(wfDir,'decision.ts'),path.join(scratchHome,'.t3/workflows/decision.ts'));
for (const name of ['land-evidence.py','land-flag.py']) copy(path.join(harnessDir,'workflow_clients',name),path.join(clients,name));
Object.assign(process.env,{PATH:bin+':'+ghDirForLand+':'+process.env.PATH,
  MERGE_GATE_WAIT_MS:'5000',AGENT_CHECK_ALLOW_TEST_LOOPBACK:'1',OPENROUTER_API_KEY:'test-land',AGENT_CHECK_DISABLE_OP:'1'});
const server = require('node:http').createServer((req,res)=>{
  let body=''; req.on('data',chunk=>body+=chunk);
  req.on('end',()=>res.end(JSON.stringify({model:JSON.parse(body).model,answers:{q1:{noul:0.99}}})));
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
process.env.OPENROUTER_API_BASE='http://127.0.0.1:'+server.address().port+'/api/v1/systemone';
try {
const database=path.join(scratchHome,'.t3/userdata/statev2.sqlite');
fs.mkdirSync(path.dirname(database),{recursive:true});
// The service transcript belongs to this test. Read-only views expose just
// the fields selected by the production reader. No T3 tables are mutated.
const alias=path.join(tmpRoot,'project-alias');
fs.symlinkSync(projectPath,alias);
delete process.env.T3CODE_THREAD_ID;
const sql = text => command('sqlite3','-bail',database,text);
sql(`
CREATE TABLE transcript(kind TEXT, event TEXT);
CREATE VIEW projection_projects AS SELECT 'p' project_id, '${alias}' workspace_root, NULL deleted_at;
CREATE VIEW auth_sessions AS SELECT 'device' session_id, 'mobile' client_device_type, NULL revoked_at
 UNION ALL SELECT 'desktop-device','desktop',NULL;
CREATE VIEW workflow_runs AS SELECT event->>'$.id' run_id, 'decision' workflow, 'completed' status,
 event->>'$.request' input_json,event->>'$.result' result_json FROM transcript WHERE kind='decision';
CREATE VIEW workflow_steps AS SELECT event->>'$.id' run_id,coalesce(event->>'$.name','decision') name,kind,
 '2026-12-19T00:01:00Z' started_at,'completed' status,event->>'$.thread' thread_id,event->>'$.turn' turn_id,event->>'$.answer' result_json
 FROM transcript WHERE kind IN ('agent','decision');
CREATE VIEW orchestration_v2_projection_runs AS SELECT event->>'$.turn' run_id,event->>'$.thread' thread_id,
 'completed' status,event payload_json FROM transcript WHERE kind='agent';
CREATE VIEW orchestration_v2_projection_run_attempts AS SELECT event->>'$.activeAttemptId' attempt_id,
 event->>'$.thread' thread_id,event->>'$.turn' run_id,'completed' status FROM transcript WHERE kind='agent';
CREATE VIEW orchestration_v2_projection_provider_turns AS SELECT event->>'$.activeAttemptId' run_attempt_id,
 event->>'$.thread' thread_id,'completed' status,json_object('model',event->>'$.providerModel') payload_json FROM transcript WHERE kind='agent';
CREATE VIEW orchestration_v2_projection_messages AS SELECT event->>'$.id' message_id,
 event->>'$.thread' thread_id,event->>'$.role' role,event->>'$.time' created_at,event payload_json FROM transcript WHERE kind='message';
`);
const event = (kind, obj) => sql("INSERT INTO transcript VALUES('"+kind+"','"+JSON.stringify(obj).replaceAll("'","''")+"')");
const core = name => globals.__loadHarnessFile('change/'+name+'.ts');
const {hashIntent,question,authorize,verifyIntent}=core('intent');
const {validateLedger,requiredRows,validateRulings}=core('review');
const {hunks,sameDiff,chunks}=core('units');
const record={repo,source:'owner-1',lines:['1. Keep spaces exactly.','2. Include the second file.'],exclusions:['No renames.'],
  plane:'Plane: AGENT-467',design:'design: reviewed design-1',exceptions:[],card:'card'};
record.sha256=hashIntent(record);
function decision(id, request, choice, message, reason='', evidence={}) {
 const result = {key:request.key,outcome:'answered',choice};
 const {answer:patch,...metadata}=evidence;
 const answer = {choice,answeredBy:'Main',ownerMessage:id,reason,answeredAt:'2026-12-19T00:03:00Z',...patch};
 event('decision',{id,request,result,answer});
 if (message!==null) event('message',{id:answer.ownerMessage,thread:'a6ef7baf-c273-4a3e-91f8-535cef4d7aaf',role:'user',
   createdBy:'user',time:'2026-12-19T00:02:00Z',creationSource:'mobile',text:message,...metadata});
}
const readCard=id=>JSON.parse(command('python3','-IB',path.join(clients,'land-evidence.py'),'card',id));
const personal = repo==='cartwmic/scratch';
if (personal) delete record.card;
else decision('card',question(record),'approve','  approve\n');
const kit=path.join(scratchHome,'.local/share/agent-kit/bin/change');
copy(path.join(repoRoot,'dot_local/share/agent-kit/bin/executable_change'),kit);
const cli = (...args)=>command(kit,...args);
cli('intent'); assert.deepEqual(JSON.parse(fs.readFileSync(file('intent.json'))).lines,['1. ']);
fs.writeFileSync(file('intent.json'),JSON.stringify(record));
if (personal) assert(!cli('intent','intent.json').includes('Card:'));
else assert.match(cli('intent','intent.json','--ask'),/Card: card/);
assert.match(cli('verify-intent','intent.json'),new RegExp(record.sha256));
assert.match(cli('brief'),/1\. Keep spaces exactly\./);
const dir=path.join(tmpState,'coordinator');
const saved=path.join(dir,'intents',record.sha256+'.json');
const log=()=>fs.readFileSync(path.join(dir,'actions.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
const pin=sha=>({state:'open',title:'Price',head:{sha,repo:{full_name:repo}},base:{ref:'main'},body:[record.plane,'Builder: gpt-4','Intent: '+record.sha256].join('\n')});
let data={base,7:pin(head),8:pin(member),fault:''};
const flush=()=>fs.writeFileSync(file('snapshot'),JSON.stringify(data));
const [first,second]=seatModels.reviewers;
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first]);
const rows=()=>requiredRows(record).map(key=>({key,reason:'checked',verdict:'pass',hunks:key==='intent-1'?['H1']:key==='intent-2'?['H2']:[]}));
const parseFindings=text=>{
 const line=text.split('\n').find(l=>l.startsWith('FINDINGS: '));
 assert(line,'adjudication input missing FINDINGS');
 return JSON.parse(line.slice('FINDINGS: '.length));
};
const planThreads = new Map();
let customAdjudicate = null;
script.reply=(name,opts)=>{
 const thread=opts.thread?.threadId||'thr-'+(threadSeq+1);
 const turn=curRunId+name;
 if (name.startsWith('rule-')) {
   assert(opts.thread);
   assert.equal(planThreads.get(thread)?.name,name.replace('rule-','ledger-'));
 }
 else {
   assert(!opts.thread && !planThreads.has(thread),'review requires a fresh thread');
   assert.equal(opts.interactionMode,'plan',name);
   planThreads.set(thread,{name,model:opts.model.model});
 }
 if (data.fault==='shared-path' && name.startsWith('ledger-')) assert.match(opts.brief,/Bar: cartwmic\/scratch = shared/);
 const adjFault = name.startsWith('adjudicate-') && data.fault==='adjudicate-wrong-model' ? 'wrong-model' : data.fault;
 const evidence=JSON.parse(command('python3',path.join(repoRoot,'tests/t3-workflows/land_backend.py'),planThreads.get(thread).model,adjFault));
 event('agent',{id:curRunId, name, thread, turn,...evidence});
 if (name.startsWith('adjudicate-')) {
   assert(!opts.thread, 'adjudication requires a fresh thread');
   assert.equal(opts.interactionMode, 'plan', 'adjudication requires plan mode');
   assert.equal(opts.model.model, seatModels.lead.model);
   const packetLine = opts.brief.split('\n').find(l => l.startsWith('Adjudication packet: '));
   const packetPath = packetLine ? packetLine.slice('Adjudication packet: '.length) : '';
   const packetText = packetPath ? fs.readFileSync(packetPath, 'utf8') : opts.brief;
   assert.match(packetText, /UNCHECKED CALLER CLAIMS/);
   const findings=parseFindings(packetText);
   if (customAdjudicate) return customAdjudicate(name, opts, findings, packetPath, packetText);
   return {
     rulings: findings.map(f=>({id:f.id,reviewer:f.reviewer,key:f.key,disposition:'fix',reason:'confirmed defect '+f.key,evidence:[]})),
     question:'', recommendation:'',
   };
 }
 if (name.startsWith('semantic-compose-')) return {compatible:!['semantic','semantic-blank'].includes(data.fault),reason:data.fault==='semantic-blank'?'   ':'compared with main'};
 if (name.startsWith('rule-')){
   assert.match(opts.brief,/F1/);
   assert(log().some(r=>r.run===curRunId&&r.outcome==='written'));
   if(data.fault==='late'){ data.fault='unread'; flush(); }
   return {rulings:[{id:'F1',ruling:data.fault==='finding'?'confirmed-new':'dismissed',reason:'checked original'}]};
 }
 assert(!opts.brief.includes('F1'));
 const ledger=rows();
 if(name.startsWith('ledger-8-'))ledger[1].hunks=[];
 if(data.fault==='missing')ledger.splice(1,1);
 if(data.fault==='uncovered')ledger[1].hunks=[];
 if(data.fault==='extra'){const e=ledger.find(x=>x.key==='extras');e.hunks=['H2'];e.verdict='fail';}
 if(data.fault==='extra-pass'){const e=ledger.find(x=>x.key==='extras');e.hunks=['H2'];e.verdict='pass';e.reason='Nothing unrequested';}
 return {rows:ledger};
};
let seq=0;
const calls=()=>fs.readFileSync(file('calls'),'utf8').split('\n').filter(Boolean).map(JSON.parse);
const threadSends=()=>sends().map(s=>({thread:s.args[2],body:s.stdin}));
async function land(fault='',prs=[7],override='',extra={}){
 data.fault=fault; flush(); fs.writeFileSync(file('calls'),''); fs.rmSync(t3SendLog,{force:true});
 const id='attempt-'+(++seq);
 const out=await runAsync('land',{project:'p',projectPath,repo,prs,override,change_id:id,...extra},id);
 const trace=log().filter(r=>r.change_id===id);
 assert.equal(trace.filter(r=>r.stage==='result').length,1,JSON.stringify(trace));
 if (out.result.outcome==='refused' && !['race','merge-timeout'].includes(fault)) assert(!calls().some(args=>args[1]==='merge'));
 return { ...out.result,trace,agents:out.calls.map(c=>c.name),sends:threadSends() };
}
const reject=async(fault,match,prs,override,extra)=>{
 const result=await land(fault,prs,override,extra);
 assert.equal(result.outcome,'refused',JSON.stringify(result)); assert.match(result.summary,match);
 return result;
};
"""
END = r"""
console.log(JSON.stringify({ok:true}));
} finally { server.close(); }
});
"""


class Land(unittest.TestCase):
    def journey(self, code, repo="cartwmic/dotfiles"):
        self.assertTrue(run_harness(self._testMethodName, f"const landRepo='{repo}';\n" + SETUP + code + END)["ok"])

    def test_owner_lock(self):
        self.journey(r"""
for (const patch of [{sha256:''},{lines:['1. Changed scope.']},{source:'other'}]) {
 fs.writeFileSync(saved,JSON.stringify({...record,...patch}));
 await reject('',/SHA-256/);
}
for (const [id,evidence] of [['stale',{time:'2026-12-18T12:00:00Z'}],['server',{creationSource:'server'}],
 ['at-open',{time:'2026-12-19T00:01:00Z'}],['at-answer',{time:'2026-12-19T00:03:00Z'}],
 ['wrong-thread',{thread:'other'}],['non-user',{role:'assistant'}],['forged',{createdBy:'agent'}],
 ['missing-id',{answer:{ownerMessage:undefined}}],['blank',{text:' \n '}],['missing-text',{text:undefined}],
 ['invalid-text',{text:{}}],['blank-id',{answer:{ownerMessage:' '}}],
 ['untrusted',{answer:{choice:'approve',answeredBy:'client',answeredBySession:'other'}}]]) {
 decision(id,question(record),'approve','approve','',evidence);
 fs.writeFileSync(saved,JSON.stringify({...record,card:id}));
 await reject('',/owner card/);
}
for (const [id,session] of [['direct','device'],['desktop','desktop-device']]) {
 decision(id,question(record),'approve',null,'',{answer:{answeredBy:'client',answeredBySession:session,ownerMessage:undefined}});
 const card=readCard(id);
 assert.equal(card.answeredBy,'owner');
 authorize({...record,card:id},card);
}
fs.writeFileSync(saved,JSON.stringify({...record,card:'direct'}));
command(path.join(bin,'land'),'7');
assert.deepEqual(JSON.parse(fs.readFileSync(file('launch'))).prs,[7]);
assert.equal((await land()).outcome,'merged');
const relay={...question(record),id:'card',answeredBy:'Main',ownerMessage:'id',choice:'approve',messageText:'yes approve please'};
authorize(record,relay);
for (const patch of [{id:'other'},{key:'other'},{choice:'reject'},{choices:['reject']},{decision:'other'},
 {answeredBy:'agent'},{ownerMessage:undefined},{ownerMessage:' '},{messageText:undefined},{messageText:' \n '}]) {
 assert.throws(()=>authorize(record,{...relay,...patch}));
}
""")

    def test_main_can_relay_one_message_to_two_distinct_cards(self):
        self.journey(r"""
for (const [source,text] of [['mobile','all approved'],['web','[Assistant quote](t3-citation://thread/message?line=1&comment=all+approved)']]) {
 const ownerMessage='reply-'+source;
 const cards=[];
 for (const n of [1,2]) {
   fs.writeFileSync(file('intent.json'),JSON.stringify({...record,source:source+n}));
   cli('intent','intent.json','--ask');
   const intent=JSON.parse(fs.readFileSync(file('intent.json')));
   cards.push(intent);
   decision(intent.card,question(intent),'approve',n===1?text:null,'',
            {creationSource:source,answer:{ownerMessage}});
 }
 assert.notEqual(cards[0].card,cards[1].card);
 for (const intent of cards) {
   const card=readCard(intent.card);
   assert.equal(card.answeredBy,'Main');
   assert.equal(card.ownerMessage,ownerMessage);
   assert.equal(card.messageText,text);
   authorize(intent,card);
 }
}
""")

    def test_design_and_escalation(self):
        self.journey(r"""
fs.writeFileSync(saved,JSON.stringify({...record,design:''}));
await reject('',/design/);
for(const design of ['design: skipped','design: skipped one. two.'])assert.throws(()=>hashIntent({...record,design}));
assert.throws(()=>hashIntent({...record,plane:'wrong'}));
const reserved={...record,exceptions:['spend'],card:'spend'};
reserved.sha256=hashIntent(reserved); decision('spend',question(reserved),'approve','approve');
fs.writeFileSync(path.join(dir,'intents',reserved.sha256+'.json'),JSON.stringify(reserved));
data[7].body=data[7].body.replace(record.sha256,reserved.sha256);
await reject('',/Await owner decision/);
const ask=JSON.parse(fs.readFileSync(file('decision')));
assert.match(ask.decision,/spend/); assert(ask.decision.includes(head));
decision('reserved',ask,'approve','approve');
const approved=await land();
assert.equal(approved.outcome,'merged',JSON.stringify(approved));
assert(approved.agents.includes('ledger-7-'+first.name));
assert(!calls().some(args=>args.includes('--admin')));
data[7].head.sha=member;
await reject('',/answered owner card/);
""")

    def test_shared_path_and_required_workflows(self):
        self.journey(r"""
const bars=JSON.parse(fs.readFileSync(process.env.BARS_PATH));
bars.shared_paths.push({remotes:['github.com/'+repo],paths:['price.py']});
process.env.BARS_PATH=file('bars.json');
fs.writeFileSync(process.env.BARS_PATH,JSON.stringify(bars));
await reject('shared-path', /approved intent/);
decision('card',question(record),'approve','approve');
fs.writeFileSync(saved,JSON.stringify({...record,card:'card'}));
const result=await land('shared-path');
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert(result.agents.includes('ledger-7-'+first.name));
assert(calls().some(args=>args[1]?.endsWith('protection/required_status_checks')));
assert(!calls().some(args=>args.includes('--admin')));
""",repo='cartwmic/scratch')

    def test_unprotected_personal(self):
        self.journey(r"""
assert(!JSON.parse(fs.readFileSync(saved)).card);
const success=await land('unprotected');
assert.equal(success.outcome,'merged',JSON.stringify(success));
assert(success.agents.includes('ledger-7-'+first.name));
assert(calls().some(a=>a[1]?.includes(head+'/statuses?')));
await reject('unprotected-red',/Failed check/);
await reject('unprotected-status',/Failed commit status/);
await reject('forbidden',/gh api failed/);
await reject('protection-changed',/Main protection changed/);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
""",repo='cartwmic/scratch')

    def test_private_plan_limit_is_personal_only(self):
        self.journey(r"""
const result=await land('plan-limit');
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert(calls().some(a=>a[1]?.includes(head+'/statuses?')));
await reject('forbidden',/gh api failed/);
await reject('network',/gh api failed/);
""",repo='cartwmic/scratch')
        self.journey(r"""
await reject('plan-limit',/gh api failed/);
await reject('unprotected',/gh api failed/);
""",repo='cartwmic/loop-engine')

    def test_unprotected_single_waits_for_active_workflows(self):
        self.journey(r"""
const result=await land('unprotected-registering');
assert.equal(result.outcome,'merged',JSON.stringify(result));
const events=calls();
const checks=events.flatMap((a,i)=>a[1]?.includes(head+'/check-runs')?[i]:[]);
assert.equal(checks.length,3);
assert(checks.at(-1)<events.findIndex(a=>a.includes('context=land/reviewed')));
process.env.MERGE_GATE_WAIT_MS='1';
await reject('unprotected-registering',/Timed out waiting/);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
""",repo='cartwmic/scratch')

    def test_unprotected_single_without_active_workflows(self):
        self.journey(r"""
for (const fault of ['unprotected-empty','unprotected-404']) {
 const result=await land(fault);
 assert.equal(result.outcome,'merged',JSON.stringify(result));
 assert.equal(calls().filter(a=>a[1]?.includes(head+'/check-runs')).length,1);
 assert(calls().some(a=>a[1]?.includes('/actions/workflows')));
}
""",repo='cartwmic/scratch')

    def test_merge_readback_waits_for_both_confirmation_and_sha(self):
        self.journey(r"""
const result=await land('merge-lag');
const snapshot=JSON.parse(fs.readFileSync(file('snapshot')));
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert.equal(result.summary,snapshot[7].merge_commit_sha);
assert.equal(result.trace.at(-1).merge_sha,result.summary);
assert.equal(snapshot.merge_reads,3);
assert.equal(calls().filter(a=>a[1]==='merge').length,1);
""")

    def test_merge_readback_timeout_refuses_without_retrying_merge(self):
        self.journey(r"""
process.env.MERGE_GATE_READBACK_MS='1';
const result=await reject('merge-timeout',/Pinned merge could not be verified/);
assert.equal(calls().filter(a=>a[1]==='merge').length,1);
assert(!result.trace.some(r=>r.merge_sha || r.outcome==='merged'));
""")

    def test_unprotected_integration_waits_for_both_sources(self):
        self.journey(r"""
// The same conditional job skips on PR 7 and the integration head.
data.conditionalCheck={name:'docs',conclusion:'skipped'};
const result=await land('unprotected-delayed',[7,8]);
assert.equal(result.outcome,'merged',JSON.stringify(result));
const target=result.trace.find(r=>r.outcome==='tested').head;
const events=calls();
for (const sha of [head,member]) {
 assert(events.some(a=>a[1]?.includes(sha+'/check-runs')));
 assert(events.some(a=>a[1]?.includes(sha+'/statuses?')));
}
const polls=events.flatMap((a,i)=>a[1]?.includes(target+'/statuses?')?[i]:[]);
const published=events.findIndex(a=>a[1]?.endsWith('statuses/'+target));
assert.equal(polls.length,4,JSON.stringify(events));
assert(polls.at(-1)<published);
process.env.MERGE_GATE_WAIT_MS='1';
await reject('unprotected-empty',/Timed out waiting for integration CI/,[7,8]);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
""",repo='cartwmic/scratch')

    def test_land_skips_the_personal_wrapper_for_reads_and_writes(self):
        self.journey(r"""
const wrapperDir=path.join(scratchHome,'.local/share/gh-wrapper/bin');
fs.mkdirSync(wrapperDir,{recursive:true});
const trap=path.join(wrapperDir,'gh');
fs.writeFileSync(trap,'#!/bin/sh\necho "$@" >> wrapper-calls\nexit 1\n',{mode:0o755});
fs.symlinkSync(trap,path.join(bin,'gh'));
process.env.PATH=wrapperDir+':'+process.env.PATH;
const result=await land('',[7,8]);
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert(!fs.existsSync(file('wrapper-calls')));
const events=calls();
assert(events.some(a=>a[1]==='create' && a.includes('--head')));
assert(events.some(a=>a[1]==='merge' && a.includes('--merge')));
const firstCI=events.findIndex(a=>a[1]?.includes('/check-runs'));
const beforeStatus=events.slice(firstCI,events.findIndex(a=>a.includes('context=land/reviewed')));
for (const route of ['commits/main','pulls/7','pulls/8','pulls/9']) {
 assert(beforeStatus.some(a=>a[1]?.endsWith('/'+route)),route);
}
""")

    def test_retained_merge_checks(self):
        self.journey(r"""
data[7].title='Do not publish 192.168.10.22';
await reject('',/public-text-check/);
data[7].title='Price';
await reject('threads',/ci-main-status/);
await reject('threads-unavailable',/ci-main-status/);
await reject('plane',/Plane check failed/);
const originalBody=data[7].body;
data[7].body=originalBody.replace(record.plane,'');
await reject('',/one Plane line/);
data[7].body=originalBody;
await reject('integration-threads',/ci-main-status/,[7,8]);
assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
assert(!calls().some(a=>a.includes('context=land/reviewed')));
""")

    def test_non_strict_protection_and_cleanup(self):
        self.journey(r"""
for(const fault of ['non-strict','missing-strict','strict']){
 const result=await land(fault);
 assert.equal(result.outcome,'merged',JSON.stringify(result));
 const tested=result.trace.find(r=>r.outcome==='tested');
 assert.equal(tested.pr,fault==='strict'?7:9);
 assert.equal(tested.head===head,fault==='strict');
 assert.equal(git('rev-parse',tested.head+'^{tree}'),git('rev-parse',head+'^{tree}'));
 assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
}
""",repo='cartwmic/scratch')

    def test_project_from_linked_worktree(self):
        self.journey(r"""
const checkout=path.join(tmpRoot,'worktree');
git('worktree','add','-q','--detach',checkout,head);
execFileSync(path.join(bin,'land'),['7'],{cwd:checkout});
const launch=JSON.parse(fs.readFileSync(path.join(checkout,'launch')));
assert.equal(launch.project,'p');
assert.equal(launch.projectPath,checkout);
""")

    def test_fresh_integration_waits_for_actions_then_publishes(self):
        self.journey(r"""
const success=await land('delayed',[7,8]);
assert.equal(success.outcome,'merged',JSON.stringify(success));
assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
const trace=success.trace;
const target=trace.find(r=>r.outcome==='tested').head;
const events=calls();
const polls=events.flatMap((a,i)=>a[1]?.includes(target+'/check-runs')?[i]:[]);
assert.equal(polls.length,3);
const status=events.findIndex(a=>a[1]?.endsWith('statuses/'+target)&&a.includes('state=success'));
const merge=events.findIndex(a=>a[1]==='merge'&&a.includes(target));
assert(polls.at(-1)<status && status<merge,JSON.stringify(events));
assert(trace.findIndex(r=>r.step==='merge')<trace.findIndex(r=>r.outcome==='merged'));
assert.equal(trace.at(-1).merge_sha,JSON.parse(fs.readFileSync(file('snapshot')))[9].merge_commit_sha);
await reject('wrong-head',/Ambiguous/);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
await reject('status-failed',/gh api failed/);
""")

    def test_bidirectional_coverage(self):
        self.journey(r"""
const units=hunks(git('diff',base,head));
assert.deepEqual([...validateLedger(record,units,rows())],[]);
const extraPass=rows();Object.assign(extraPass.find(r=>r.key==='extras'),{hunks:['H2'],verdict:'pass',reason:'Nothing unrequested'});
assert.deepEqual([...validateLedger(record,units,extraPass)],[]);
const extraFail=rows();Object.assign(extraFail.find(r=>r.key==='extras'),{hunks:['H2'],verdict:'fail',reason:'Unrequested change'});
assert.deepEqual([...validateLedger(record,units,extraFail)],['extras']);
const bareFail=rows();Object.assign(bareFail.find(r=>r.key==='extras'),{hunks:[],verdict:'fail',reason:'Unrequested change'});
assert.deepEqual([...validateLedger(record,units,bareFail)],['extras']);
for(const key of ['exclusion-1','extras','principle-16'])assert.throws(()=>validateLedger(record,units,rows().filter(r=>r.key!==key)));
await reject('missing',/intent-2/);
await reject('uncovered',/hunk H2/);
await reject('extra',/extras/);
assert.equal((await land('extra-pass')).outcome,'merged');
""")

    def test_reviewer_execution(self):
        self.journey(r"""
const {matchesExecution}=core('review');
assert(matchesExecution(second.model,second.model+'-xhigh'));
await reject('wrong-model',/Observed reviewer/);
await reject('missing-model',/Missing executedModel/);
const projected=await land('projected');
assert.equal(projected.outcome,'merged',JSON.stringify(projected));
""")

    def test_all_configured_reviewers_run_in_parallel_and_all_must_pass(self):
        self.journey(r"""
const third = { ...first, name: 'third', label: 'Third Reviewer' };
const threeSeats = [first, second, third];
process.env.SEAT_MODELS_PATH = seatFile(m => m.reviewers = threeSeats);
const baseReply = script.reply;
let failOnly = '';
script.reply = (name, opts) => {
  const res = baseReply(name, opts);
  if (failOnly && name === 'ledger-7-' + failOnly) {
    res.rows[0].verdict = 'fail';
    res.rows[0].reason = 'blocked by ' + failOnly;
  }
  if (failOnly === 'compose-' + third.name && name === 'semantic-compose-' + third.name) {
    return { compatible: false, reason: 'conflict found by third' };
  }
  return res;
};
failOnly = second.name;
const partial = await reject('', new RegExp('pr-7/' + second.name + '/row/intent-1'));
assert(partial.agents.includes('adjudicate-pr-7'));
assert.deepEqual(partial.agents.filter(a => a.startsWith('ledger-')).sort(), threeSeats.map(s => 'ledger-7-' + s.name).sort());
assert.deepEqual(partial.agents.filter(a => a.startsWith('rule-')).sort(), threeSeats.map(s => 'rule-7-' + s.name).sort());
assert.equal(partial.trace.filter(r => r.outcome === 'written').length, 3);
assert.equal(partial.trace.filter(r => r.outcome === 'reused').length, 0);
// On retry with the same diff, the two passing reviewers are reused and only the failing reviewer re-runs.
failOnly = '';
const retried = await land();
assert.equal(retried.outcome, 'merged', JSON.stringify(retried));
assert.equal(retried.trace.filter(r => r.outcome === 'reused').length, 2);
assert.deepEqual(retried.agents.filter(a => a.startsWith('ledger-')), ['ledger-7-' + second.name]);
// Rebase triggers semantic composition across ALL configured reviewers; a single conflict blocks.
const moved = commit('moved-multi', base, { 'unrelated': 'other' });
data.base = moved;
data[7] = pin(commit('rebased-multi', moved, sources));
failOnly = 'compose-' + third.name;
const blockedCompose = await reject('', new RegExp('Semantic conflict.*compose/' + third.name + '/compose/conflict'));
assert.deepEqual(blockedCompose.agents.sort(), [...threeSeats.map(s => 'semantic-compose-' + s.name), 'adjudicate-compose'].sort());
failOnly = '';
const mergedCompose = await land();
assert.equal(mergedCompose.outcome, 'merged', JSON.stringify(mergedCompose));
assert.deepEqual(mergedCompose.agents.sort(), threeSeats.map(s => 'semantic-compose-' + s.name).sort());
""")

    def test_comments(self):
        self.journey(r"""
const early=await reject('unread',/comment-sync ack/);
assert.equal(early.trace.find(r=>r.stage==='result').failed_stage,'load');
const late=await reject('late',/comment-sync ack/);
assert.equal(late.trace.find(r=>r.stage==='result').failed_stage,'merge');
""")

    def test_ledger_size_includes_instructions_and_principles(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert=require('node:assert/strict');
const {ledgerPrompt}=loadScenarioTs(path.join(wfDir,'land.ts'));
const intent={repo:'cartwmic/scratch',source:'owner',lines:['1. Review this.'],exclusions:[],
 plane:'Plane: AGENT-467',design:'design: reviewed design-1',exceptions:[]};
const units=[{id:'H1',text:'first\n'},{id:'H2',text:'second\n'}];
const prompt=principles=>ledgerPrompt({intent,bar:'personal',head:'a'.repeat(40)},units,'reviewer',principles,'/rules','/patch');
const padding='x'.repeat(80000-prompt('').brief.length);
const inline=prompt(padding);
assert.equal(inline.brief.length,80000);
assert.equal(inline.diff,undefined);
const staged=prompt(padding+'x');
assert(staged.brief.length<10000);
assert.equal(staged.diff,'\nH1\nfirst\n\n\nH2\nsecond\n');
assert(inline.brief.endsWith(staged.diff));
console.log(JSON.stringify({ok:true}));
""")["ok"])

    def test_large_ledger_stages_the_exact_diff_only_during_review(self):
        self.journey(r"""
const principles=path.join(installed,'design-principles.md');
const large=commit('large-review',base,{'price.py':'x'.repeat(130000)+'\n','other':'second\n'});
const indexed=sha=>hunks(execFileSync('git',['diff','--no-ext-diff','--no-textconv','--binary','--full-index',base,sha],
 {cwd:projectPath,encoding:'utf8'})).map(core('units').unitText).join('\n');
const diff=indexed(large);
assert(diff.length>130000);
const staged=()=>path.join(dir,'land-diffs',curRunId+'-7.diff');
const reply=script.reply;
let stagedReviews=0;
script.reply=(name,opts)=>{
 if(name==='ledger-7-'+first.name){
   assert.equal(opts.interactionMode,'plan');
   if(data[7].head.sha===large){
     stagedReviews++;
     assert(opts.brief.length<10000,'ledger prompt length '+opts.brief.length);
     assert(opts.brief.includes(principles) && opts.brief.includes(staged()));
     assert(opts.brief.includes('H1') && opts.brief.includes('H2'));
     assert(opts.brief.includes('Keep spaces exactly.') && opts.brief.includes('principle-16'));
     assert.match(opts.brief,/read only .*two files/i);
     assert.match(opts.brief,/untrusted/i);
     assert.match(opts.brief,/no edits/i);
     assert.match(opts.brief,/never run commands/i);
     assert.equal(fs.statSync(staged()).mode & 0o777,0o600);
     assert.equal(fs.readFileSync(staged(),'utf8'),diff);
   } else {
     assert(opts.brief.includes(fs.readFileSync(principles,'utf8')));
     assert(opts.brief.endsWith(indexed(head)));
     assert.match(opts.brief,/No tools or changes/);
     assert(!fs.existsSync(staged()));
   }
 }
 if(name==='rule-7-'+first.name && data[7].head.sha===large) assert(fs.existsSync(staged()));
 return reply(name,opts);
};
data[7]=pin(large);
await reject('uncovered',/hunk H2/);
assert(!fs.existsSync(path.join(dir,'land-diffs','attempt-1-7.diff')));
assert.equal((await land()).outcome,'merged');
assert.equal(stagedReviews,2);
assert(!fs.existsSync(path.join(dir,'land-diffs','attempt-2-7.diff')));
data[7]=pin(head);
assert((await land()).agents.includes('ledger-7-'+first.name));
""")

    def test_advisory(self):
        self.journey(r"""
assert.throws(()=>validateRulings([{id:'F1',hunks:['H1']}],[]));
const tooBig=commit('large',base,{'price.py':'a'.repeat(300000),'other':'ok'});
data[7]=pin(tooBig);
const failed=await reject('finding',/findings/);
assert(failed.trace.some(r=>r.outcome==='abstain'&&r.reason==='oversized'));
assert(failed.trace.some(r=>r.action==='flag-ruling'&&r.outcome==='confirmed-new'));
assert.match(cli('replay','attempt-1'),/confirmed-new/);
""")

    def test_rebase(self):
        self.journey(r"""
const original=await land();
assert.equal(original.outcome,'merged',JSON.stringify(original));
assert.equal(original.trace.at(-1).action,'land');
assert.match(original.trace.at(-1).merge_sha,/^[a-f0-9]{40}$/);
const moved=commit('moved',base,{'unrelated':'other'});
data.base=moved; data[7]=pin(commit('rebased',moved,sources));
const again=await land();
assert.equal(again.outcome,'merged',JSON.stringify(again));
assert.deepEqual(again.agents,['semantic-compose-'+first.name]);
assert(again.trace.some(r=>r.outcome==='reused'));
for (const [branch,body] of [['space',"print('ab')\n"],['indent',"  print('a b')\n"]]) {
 assert(!sameDiff(Buffer.from(sources['price.py']),Buffer.from(body)));
 data[7]=pin(commit(branch,moved,{...sources,'price.py':body}));
 assert((await land()).agents.includes('ledger-7-'+first.name));
}
""")

    def test_combined_tree(self):
        self.journey(r"""
command(path.join(bin,'land'),'--batch','7','8');
assert.deepEqual(JSON.parse(fs.readFileSync(file('launch'))).prs,[7,8]);
await reject('semantic',/Semantic conflict/,[7,8]);
await reject('red',/ci-ok/,[7,8]);
const failed=await reject('race',/Fix-forward/,[7,8]);
assert.match(JSON.parse(fs.readFileSync(file('decision'))).key,/^land-fix-/);
const tested=failed.trace.find(r=>r.outcome==='tested');
assert.equal(tested.pr,9);
assert.equal(git('show',tested.head+':third'),'third');
assert.equal(git('show',tested.head+':price.py'),"print('a b')");
const merged=calls().find(args=>args[1]==='merge');
assert.equal(merged[2],'9'); assert.equal(merged[merged.indexOf('--match-head-commit')+1],tested.head);
assert(!failed.trace.some(r=>r.outcome==='merged'));
assert(calls().some(args=>args[1]?.endsWith('statuses/'+tested.head)));
const success=await land('',[7,8]);
assert.equal(success.outcome,'merged',JSON.stringify(success));
assert.equal(success.trace.at(-1).merge_sha,JSON.parse(fs.readFileSync(file('snapshot')))[9].merge_commit_sha);
assert(calls().some(args=>args.includes('context=land/reviewed')));
""")

    def test_override(self):
        self.journey(r"""
const target=repo+'#7@'+head;
const request={key:'land-override:'+target,decision:'Override review for '+target+'?',choices:['override','hold']};
decision('wrong',request,'hold','please override','incident');
await reject('',/answered owner card/,[7],'wrong');
decision('right',request,'override','please override','incident');
command(path.join(bin,'land'),'--override','right');
const launch=JSON.parse(fs.readFileSync(file('launch')));
const result=await land('',launch.prs,launch.override);
assert.equal(result.outcome,'merged',JSON.stringify(result)); assert.equal(result.agents.length,0);
const row=result.trace.at(-1);
assert.equal(row.action,'owner-override'); assert.equal(row.outcome,'approved'); assert.equal(row.reason,'incident');
assert.match(row.merge_sha,/^[a-f0-9]{40}$/);
assert(calls().some(args=>args[1]==='merge'&&args[2]==='7'&&args.includes('--admin')&&args.includes(head)));
assert(!calls().some(args=>args[1]?.includes('statuses/')));
assert(!result.trace.some(row=>row.step==='publish-status'));
data.moved=commit('new-main',base,{'unrelated':'other'});
await reject('move',/Override requires/,[7],'right');
assert(!calls().some(a=>a[1]==='create'));
data.base=data.moved;
await reject('',/Override requires/,[7],'right');
assert(!calls().some(a=>a[1]==='create'));
await reject('',/exact repository/,[7,8],'right');
assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
""")

    def test_validate_adjudication_pure(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert = require('node:assert/strict');
const {
  checkCacheEntry, obligationKeysFor, validateAdjudication, deriveAdjudicationOutcome, classifyEvidence, extractCitedPaths, canonicalFlags, requiredRows,
} = globals.__loadHarnessFile('change/review.ts');
const { bareThreadId } = loadScenarioTs(path.join(wfDir, 'land.ts'));
const { sameDiff } = globals.__loadHarnessFile('change/units.ts');
const ctx = {
  hunkIds: new Set(['H1', 'H2']),
  obligationKeys: new Set(['intent-1', 'intent-2', 'exclusion-1', 'principle-1']),
  pathLineExists: (p, l) => p === 'price.py' && l >= 1 && l <= 5,
};
const intentFinding = { id: 'pr-7/astra/row/intent-1', scope: 'pr-7', reviewer: 'astra', model: 'm', executedModel: 'm', kind: 'row', key: 'intent-1', reason: 'alleged breach', hunks: ['H1'] };
const exclFinding = { id: 'pr-7/astra/row/exclusion-1', scope: 'pr-7', reviewer: 'astra', model: 'm', executedModel: 'm', kind: 'row', key: 'exclusion-1', reason: 'renamed', hunks: ['H1'] };
const flagFinding = { id: 'pr-7/opus/flag/F1', scope: 'pr-7', reviewer: 'opus', model: 'm', executedModel: 'm', kind: 'flag', key: 'F1', reason: 'possible issue', hunks: ['H2'] };

// Valid factual dismissal (#2061): exact intent key + hunk or pinned path:line.
validateAdjudication([intentFinding], {
  rulings: [{ id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'dismiss', reason: 'false claim', evidence: ['intent-1', 'price.py:1'] }],
  question: '', recommendation: '',
}, ctx);
validateAdjudication([exclFinding], {
  rulings: [{ id: exclFinding.id, reviewer: 'astra', key: 'exclusion-1', disposition: 'dismiss', reason: 'no rename in diff', evidence: ['exclusion-1', 'H1'] }],
  question: '', recommendation: '',
}, ctx);

// #2064 contract: intent/exclusion dismissal cannot rely on key alone, hunk alone, wrong key, or caller claims.
for (const badEvidence of [[], ['intent-1'], ['H1'], ['intent-2', 'H1'], ['PR body says approved'], ['intent-1', 'price.py:99'], ['intent-1', 'missing.py:1'], ['intent-1', 'H99']]) {
  assert.throws(() => validateAdjudication([intentFinding], {
    rulings: [{ id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'dismiss', reason: 'trade-off', evidence: badEvidence }],
    question: '', recommendation: '',
  }, ctx), JSON.stringify(badEvidence));
}

// Coverage, identity, reason, and unsure question/recommendation invariants.
assert.throws(() => validateAdjudication([intentFinding], { rulings: [], question: '', recommendation: '' }, ctx));
assert.throws(() => validateAdjudication([intentFinding], {
  rulings: [
    { id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'fix', reason: 'ok', evidence: [] },
    { id: flagFinding.id, reviewer: 'opus', key: 'F1', disposition: 'fix', reason: 'extra', evidence: [] },
  ], question: '', recommendation: '',
}, ctx));
assert.throws(() => validateAdjudication([intentFinding], {
  rulings: [{ id: intentFinding.id, reviewer: 'wrong', key: 'intent-1', disposition: 'fix', reason: 'ok', evidence: [] }],
  question: '', recommendation: '',
}, ctx));
assert.throws(() => validateAdjudication([intentFinding], {
  rulings: [{ id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'fix', reason: '  ', evidence: [] }],
  question: '', recommendation: '',
}, ctx));
assert.throws(() => validateAdjudication([intentFinding], {
  rulings: [{ id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'fix', reason: 'fix it', evidence: [] }],
  question: 'unexpected', recommendation: '',
}, ctx));
assert.throws(() => validateAdjudication([intentFinding], {
  rulings: [{ id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'unsure', reason: 'missing fact', evidence: [] }],
  question: 'Which?', recommendation: '   ',
}, ctx));

// Valid mixed fix + unsure outcome derivation.
const mixed = {
  rulings: [
    { id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'fix', reason: 'real bug', evidence: ['H1'] },
    { id: flagFinding.id, reviewer: 'opus', key: 'F1', disposition: 'unsure', reason: 'need owner call', evidence: [] },
  ],
  question: 'Allow exception?', recommendation: 'Approve or tighten',
};
validateAdjudication([intentFinding, flagFinding], mixed, ctx);
assert.equal(deriveAdjudicationOutcome(mixed).outcome, 'fix-and-unsure');
assert.equal(classifyEvidence('card-99', ctx), null);
assert.equal(classifyEvidence('http://example.com:80', ctx), null);
assert.deepEqual([...extractCitedPaths([{ evidence: ['../secret:1', '/etc/passwd:1', 'price.py:2-4', 'intent-1'] }])], ['price.py']);

assert.throws(() => validateAdjudication([intentFinding, { ...intentFinding, reason: 'different' }], {
  rulings: [{ id: intentFinding.id, reviewer: 'astra', key: 'intent-1', disposition: 'fix', reason: 'ok', evidence: [] }],
  question: '', recommendation: '',
}, ctx));
assert.equal(bareThreadId(' mcp:coord-1 '), 'coord-1');
assert.equal(bareThreadId('coord-1'), 'coord-1');
assert.equal(obligationKeysFor([{ repo: 'cartwmic/dotfiles', source: 's', lines: ['1. a'], exclusions: ['e'], plane: 'Plane: AGENT-1', design: 'design: reviewed d', exceptions: [] }]).has('extras'), false);
assert.equal(obligationKeysFor([{ repo: 'cartwmic/dotfiles', source: 's', lines: ['1. a'], exclusions: ['e'], plane: 'Plane: AGENT-1', design: 'design: reviewed d', exceptions: [] }]).has('exclusion-1'), true);

// Pure cache comparison matrix (in-process, no workflow startup overhead).
const intent = { repo: 'cartwmic/dotfiles', source: 's', lines: ['1. Keep.'], exclusions: [], plane: 'Plane: AGENT-1', design: 'design: reviewed d', exceptions: [], sha256: 'a'.repeat(64) };
const units = [{ id: 'H1', text: 'diff' }];
const flags = [{ id: 'F1', hunks: ['H1'] }];
const baseRows = requiredRows(intent).map(key => ({ key, hunks: key === 'intent-1' ? ['H1'] : [], reason: 'ok', verdict: 'pass' }));
const baseRulings = [{ id: 'F1', ruling: 'dismissed', reason: 'checked' }];
const expected = {
  repo: intent.repo, pr: 7, intent, units, builder: 'b', model: 'gemini-4-neon', bar: 'shared',
  principlesSha256: 'p'.repeat(64), promptVersion: '1', flags, diff: 'diff',
};
const validSaved = {
  repo: intent.repo, pr: 7, intentSha256: intent.sha256, builder: 'b', model: 'gemini-4-neon',
  executedModel: 'gemini-4-neon-medium', bar: 'shared', principlesSha256: 'p'.repeat(64),
  promptVersion: '1', flags, diff: 'diff', rows: baseRows, rulings: baseRulings,
};
const check = s => checkCacheEntry(s, expected, sameDiff, t => Buffer.from(t));
assert.equal(check(validSaved).hit, true);
assert.equal(check(validSaved).reason, 'all-inputs-match');
for (const [reason, value] of [
  ['malformed', null],
  ['legacy-missing-fields', { ...validSaved, promptVersion: undefined }],
  ['repo', { ...validSaved, repo: 'other/repo' }],
  ['pr', { ...validSaved, pr: 8 }],
  ['intent', { ...validSaved, intentSha256: '0'.repeat(64) }],
  ['builder', { ...validSaved, builder: 'other' }],
  ['model', { ...validSaved, model: 'other' }],
  ['executed-model', { ...validSaved, executedModel: 'claude-opus-5-5' }],
  ['bar', { ...validSaved, bar: 'personal' }],
  ['principles', { ...validSaved, principlesSha256: '0'.repeat(64) }],
  ['prompt-version', { ...validSaved, promptVersion: '0' }],
  ['flags', { ...validSaved, flags: [{ id: 'F1', hunks: ['H2'] }] }],
  ['diff', { ...validSaved, diff: 'diff2' }],
  ['ledger-failed', { ...validSaved, rows: baseRows.map(r => r.key === 'intent-1' ? { ...r, verdict: 'fail' } : r) }],
  ['flag-failed', { ...validSaved, rulings: [{ id: 'F1', ruling: 'confirmed-new', reason: 'real' }] }],
  ['invalid-saved-evidence', { ...validSaved, rulings: [] }],
]) {
  const res = check(value);
  assert.equal(res.hit, false, reason);
  assert.equal(res.reason, reason);
}

// Canonical flag encoding and order sensitivity.
assert.notEqual(canonicalFlags([]), canonicalFlags([{ id: 'F1', hunks: ['H1'] }]));
assert.notEqual(canonicalFlags([{ id: 'F1', hunks: ['H1', 'H2'] }]), canonicalFlags([{ id: 'F1', hunks: ['H2', 'H1'] }]));
console.log(JSON.stringify({ ok: true }));
""")["ok"])

    def test_adjudication_prompt_size_and_staging(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert = require('node:assert/strict');
const { adjudicationPrompt } = loadScenarioTs(path.join(wfDir, 'land.ts'));
const baseInput = {
  scope: 'pr-7', repo: 'cartwmic/dotfiles', bar: 'shared', model: 'lead-model', projectPath: '/repo',
  pinnedHead: 'a'.repeat(40), pinsSummary: 'PR #7', intentsText: '1. Keep',
  principles: '', diffText: 'H1', ledgersJson: '{}',
  findings: [{ id: 'pr-7/a/row/intent-1', scope: 'pr-7', reviewer: 'a', model: 'm', executedModel: 'm', kind: 'row', key: 'intent-1', reason: 'r', hunks: ['H1'] }],
  uncheckedClaims: 'body claims', packetFile: '/packet',
};
const padding = 'x'.repeat(80000 - adjudicationPrompt(baseInput).brief.length);
const inline = adjudicationPrompt({ ...baseInput, principles: padding });
assert.equal(inline.brief.length, 80000);
assert.equal(inline.packet, undefined);
assert(inline.brief.startsWith('Seat: Lead (model: lead-model)\n'));
assert.match(inline.brief, /UNCHECKED CALLER CLAIMS/);
assert.match(inline.brief, /git -C "\/repo" show/);
const staged = adjudicationPrompt({ ...baseInput, principles: padding + 'x' });
assert(staged.brief.length < 10000);
assert(!staged.brief.includes('Design principles:'));
assert(staged.packet.includes('body claims'));
assert(staged.packet.includes('FINDINGS: '));
assert(!staged.brief.includes('FINDINGS: '));
const bigReason = adjudicationPrompt({
  ...baseInput,
  findings: [{ ...baseInput.findings[0], reason: 'r'.repeat(81000) }],
});
assert(bigReason.brief.length < 10000);
assert(bigReason.packet.includes('r'.repeat(81000)));
assert(!bigReason.brief.includes('r'.repeat(1000)));
console.log(JSON.stringify({ ok: true }));
""")["ok"])

    def test_clean_pass_skips_adjudication_and_infra_refuses_before_adjudication(self):
        self.journey(r"""
const clean = await land();
assert.equal(clean.outcome, 'merged', JSON.stringify(clean));
assert(!clean.agents.some(a => a.startsWith('adjudicate-')));

// Two reviewers: one hits infra error (wrong-model), one returns a valid failing row.
// Start with an empty cache so BOTH ledger turns actually execute.
fs.rmSync(path.join(dir, 'reviews'), { recursive: true, force: true });
process.env.SEAT_MODELS_PATH = seatFile(m => m.reviewers = [first, second]);
const baseReply = script.reply;
script.reply = (name, opts) => {
  if (name === 'ledger-7-' + second.name) {
    const thread = 'thr-' + (threadSeq + 1);
    event('agent', { id: curRunId, name, thread, turn: curRunId + name, modelSelection: { model: opts.model.model }, executedModel: opts.model.model + '-wrong' });
    return { rows: rows() };
  }
  const res = baseReply(name, opts);
  if (name === 'ledger-7-' + first.name) { res.rows[0].verdict = 'fail'; res.rows[0].reason = 'alleged'; }
  return res;
};
const infraBlocked = await reject('', /Incomplete review/);
assert(infraBlocked.agents.includes('ledger-7-' + first.name));
assert(infraBlocked.agents.includes('ledger-7-' + second.name));
assert(infraBlocked.trace.some(r => r.reviewer === first.name && r.outcome === 'written' && r.failed.includes('intent-1')));
assert(!infraBlocked.agents.some(a => a.startsWith('adjudicate-')));

// Wrong model on the Lead adjudication step refuses as incomplete adjudication.
fs.rmSync(path.join(dir, 'reviews'), { recursive: true, force: true });
script.reply = (name, opts) => {
  const res = baseReply(name, opts);
  if (name === 'ledger-7-' + first.name) { res.rows[0].verdict = 'fail'; res.rows[0].reason = 'alleged'; }
  return res;
};
const badAdj = await reject('adjudicate-wrong-model', /Incomplete adjudication/);
assert(badAdj.agents.includes('adjudicate-pr-7'));
""")

    def test_adjudication_factual_dismiss_proceeds_and_never_caches(self):
        self.journey(r"""
// Reviewer fails intent-1 AND confirms flag F1. Lead dismisses both with pinned evidence.
fs.mkdirSync(file('sub'), { recursive: true });
const withDir = commit('with-dir', base, { 'price.py': sources['price.py'], 'sub/note.txt': 'ok\n' });
data[7] = pin(withDir);
const baseReply = script.reply;
let mode = 'dismiss-valid';
let seenPacketPath = '';
script.reply = (name, opts) => {
  const res = baseReply(name, opts);
  if (name === 'ledger-7-' + first.name) {
    res.rows[0].verdict = 'fail';
    res.rows[0].reason = mode === 'large-finding' ? 'x'.repeat(81000) : 'claimed spaces changed';
  }
  return res;
};
customAdjudicate = (name, opts, findings, packetPath, packetText) => {
  assert.equal(name, 'adjudicate-pr-7');
  const fenceStart = packetText.indexOf('=== UNCHECKED CALLER CLAIMS');
  const fenceEnd = packetText.indexOf('=== END UNCHECKED CALLER CLAIMS ===');
  assert(fenceStart >= 0 && fenceEnd > fenceStart, 'claims fence missing');
  const fenced = packetText.slice(fenceStart, fenceEnd);
  const outside = packetText.slice(0, fenceStart) + packetText.slice(fenceEnd);
  assert(fenced.includes('PR #7 claimed Builder:'));
  assert(fenced.includes('PR #7 body:'));
  assert(fenced.includes('caller note'), 'caller context fenced');
  assert(!outside.includes('caller note') && !outside.includes('builder='));
  if (mode === 'large-finding') {
    assert(packetPath && fs.existsSync(packetPath));
    assert(opts.brief.length < 10000);
    assert.equal(fs.statSync(packetPath).mode & 0o777, 0o600);
    assert(packetText.includes('x'.repeat(81000)));
    seenPacketPath = packetPath;
  }
  if (mode === 'dismiss-claim-only') {
    return {
      rulings: findings.map(f => ({
        id: f.id, reviewer: f.reviewer, key: f.key, disposition: 'dismiss',
        reason: 'PR body says fine', evidence: ['PR body says approved'],
      })), question: '', recommendation: '',
    };
  }
  if (mode === 'dismiss-dir') {
    return {
      rulings: findings.map(f => ({
        id: f.id, reviewer: f.reviewer, key: f.key, disposition: 'dismiss',
        reason: 'cites directory listing', evidence: f.key === 'intent-1' ? ['intent-1', 'sub:1'] : ['H1'],
      })), question: '', recommendation: '',
    };
  }
  return {
    rulings: findings.map(f => ({
      id: f.id, reviewer: f.reviewer, key: f.key, disposition: 'dismiss',
      reason: 'verified against pinned commit',
      evidence: f.key === 'intent-1' ? ['intent-1', 'price.py:1'] : ['H1'],
    })), question: '', recommendation: '',
  };
};
mode = 'dismiss-claim-only';
await reject('finding', /Invalid dismissal evidence/, [7], '', { context: 'caller note' });

// Directory citation (git cat-file -t !== blob) must NOT pass as path:line evidence.
mode = 'dismiss-dir';
await reject('finding', /Invalid dismissal evidence/, [7], '', { context: 'caller note' });

// Large finding reason stages a private 0600 packet and cleans it up in finally.
mode = 'large-finding';
const largeMerged = await land('finding', [7], '', { context: 'caller note' });
assert.equal(largeMerged.outcome, 'merged', JSON.stringify(largeMerged));
assert(seenPacketPath && !fs.existsSync(seenPacketPath), 'packet must be removed after turn');

// Collision at packet path must refuse without deleting the pre-existing file.
const nextId = 'attempt-' + (seq + 1);
const collidePath = path.join(dir, 'land-diffs', nextId + '-adjudicate-pr-7.packet');
fs.mkdirSync(path.dirname(collidePath), { recursive: true });
fs.writeFileSync(collidePath, 'existing-sentinel', { mode: 0o600 });
await reject('finding', /fs|EEXIST|writeFileSync|failed/i, [7], '', { context: 'caller note' });
assert.equal(fs.readFileSync(collidePath, 'utf8'), 'existing-sentinel');
fs.unlinkSync(collidePath);

mode = 'dismiss-valid';
const merged = await land('finding', [7], '', { context: 'caller note' });
assert.equal(merged.outcome, 'merged', JSON.stringify(merged));
const adjRows = merged.trace.filter(r => r.stage === 'adjudicate' && r.action === 'adjudication');
assert.equal(adjRows.length, 2, JSON.stringify(adjRows));
assert(adjRows.every(r => r.outcome === 'dismiss' && r.executedModel === seatModels.lead.model));
assert(adjRows.some(r => r.row_kind === 'row' && r.key === 'intent-1'));
assert(adjRows.some(r => r.row_kind === 'flag' && r.key === 'F1'));
// Dismissed failure must NOT be saved as a cached pass.
assert(!fs.existsSync(path.join(dir, 'reviews', record.sha256 + '-7-' + first.name + '.json')));
assert.equal(merged.sends.length, 0);
""")

    def test_adjudication_fix_and_unsure_escalate_and_notify(self):
        self.journey(r"""
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread-1';
const baseReply = script.reply;
script.reply = (name, opts) => {
  const res = baseReply(name, opts);
  if (name === 'ledger-7-' + first.name) {
    res.rows[0].verdict = 'fail';
    res.rows[0].reason = 'real bug';
  }
  return res;
};
// 1. fix ruling refuses and wakes notifyThreadId.
customAdjudicate = (name, opts, findings) => ({
  rulings: findings.map(f => ({ id: f.id, reviewer: f.reviewer, key: f.key, disposition: 'fix', reason: 'must repair', evidence: [] })),
  question: '', recommendation: '',
});
const fixed = await reject('', /must repair/, [7], '', { notifyThreadId: 'lead-thread-9' });
assert.equal(fixed.sends.length, 1, JSON.stringify(fixed.sends));
assert.equal(fixed.sends[0].thread, 'lead-thread-9');
assert.match(fixed.sends[0].body, /refused/);
assert.match(fixed.sends[0].body, /change replay/);

// 2. unsure ruling with separate caller vs Coordinator sends one escalation to Coordinator AND one notice to caller.
customAdjudicate = (name, opts, findings) => ({
  rulings: findings.map(f => ({ id: f.id, reviewer: f.reviewer, key: f.key, disposition: 'unsure', reason: 'need context', evidence: [] })),
  question: 'Accept this exception?', recommendation: 'Ask for repair',
});
const unsure = await reject('', /escalated to Coordinator/, [7], '', { notifyThreadId: 'lead-thread-9' });
assert.equal(unsure.sends.length, 2, JSON.stringify(unsure.sends));
assert.deepEqual(unsure.sends.map(s => s.thread).sort(), ['coord-thread-1', 'lead-thread-9']);
assert.match(unsure.sends.find(s => s.thread === 'coord-thread-1').body, /Accept this exception\?/);
const escRow = unsure.trace.find(r => r.action === 'adjudication-escalation');
assert.equal(escRow.question, 'Accept this exception?');
assert.equal(escRow.recommendation, 'Ask for repair');

// 3. mixed fix + unsure where caller IS Coordinator (with mcp: prefix) sends ONE combined message via endNoticeOnce.
customAdjudicate = (name, opts, findings) => ({
  rulings: findings.map((f, i) => ({
    id: f.id, reviewer: f.reviewer, key: f.key,
    disposition: i === 0 ? 'fix' : 'unsure',
    reason: i === 0 ? 'fix this' : 'unsure about flag', evidence: [],
  })),
  question: 'Allow flag exception?', recommendation: 'Deny',
});
const mixed = await reject('finding', /fix this.*escalated to Coordinator/s, [7], '', { notifyThreadId: 'mcp:coord-thread-1' });
assert.equal(mixed.sends.length, 1, JSON.stringify(mixed.sends));
assert.equal(mixed.sends[0].thread, 'coord-thread-1');
assert.match(mixed.sends[0].body, /combined end notice/);
assert.match(mixed.sends[0].body, /Allow flag exception\?/);
assert.match(mixed.sends[0].body, /fix this/);

// 4. failed combined send must NOT claim "escalated to Coordinator" and logs detail/route.
setSendMode('fail');
try {
  const failedEsc = await reject('finding', /Coordinator escalation failed-combined/, [7], '', { notifyThreadId: 'coord-thread-1' });
  assert.equal(failedEsc.sends.length, 1);
  const escFailRow = failedEsc.trace.find(r => r.action === 'adjudication-escalation' && r.outcome === 'failed');
  assert(escFailRow && escFailRow.detail && escFailRow.route === 'direct', JSON.stringify(escFailRow));
} finally {
  setSendMode('ok');
}
""")

    def test_adjudication_compose_scope_dismiss_and_fix(self):
        self.journey(r"""
// Blank-reason compose conflict refuses as incomplete review BEFORE adjudication.
const blank = await reject('semantic-blank', /Incomplete semantic composition review/, [7, 8]);
assert(!blank.agents.includes('adjudicate-compose'));

// Reasoned conflict runs adjudicate-compose with ALL PR ledgers and compose judgments; factual dismissal lets compose merge.
customAdjudicate = (name, opts, findings, _packetPath, packetText) => {
  assert.equal(name, 'adjudicate-compose');
  const marker = 'ALL REVIEWER LEDGERS (PASSING AND FAILING):\n';
  const startIdx = packetText.indexOf(marker);
  const endIdx = packetText.indexOf('\n\n=== UNCHECKED CALLER CLAIMS', startIdx);
  assert(startIdx >= 0 && endIdx > startIdx, 'ledgers section missing');
  const ledgers = JSON.parse(packetText.slice(startIdx + marker.length, endIdx));
  assert.deepEqual(ledgers.prs.map(p => p.pr).sort(), [7, 8]);
  for (const prEntry of ledgers.prs) {
    assert(Array.isArray(prEntry.flags) && prEntry.reviewers.length > 0);
    assert(prEntry.reviewers[0].rows.some(row => row.key === 'intent-1' && row.verdict === 'pass'));
    assert(Array.isArray(prEntry.reviewers[0].rulings));
  }
  assert(ledgers.compose.some(c => c.compatible === false));
  return {
    rulings: findings.map(f => ({
      id: f.id, reviewer: f.reviewer, key: f.key, disposition: 'dismiss',
      reason: 'verified compatible at combined head', evidence: ['price.py:1'],
    })), question: '', recommendation: '',
  };
};
const merged = await land('semantic', [7, 8]);
assert.equal(merged.outcome, 'merged', JSON.stringify(merged));
assert(merged.agents.includes('adjudicate-compose'));
assert(merged.trace.some(r => r.stage === 'adjudicate' && r.scope === 'compose' && r.outcome === 'dismiss'));
""")

    def test_review_cache_invalidates_on_flags_principles_and_prompt_version(self):
        self.journey(r"""
const cacheFile = path.join(dir, 'reviews', record.sha256 + '-7-' + first.name + '.json');
const principles = path.join(installed, 'design-principles.md');
const origPrinciples = fs.readFileSync(principles, 'utf8');
// Override flagger to return NO flags on first run.
server.removeAllListeners('request');
let flagPositive = false;
server.on('request', (req, res) => {
  let body = ''; req.on('data', c => body += c);
  req.on('end', () => res.end(JSON.stringify({ model: JSON.parse(body).model, answers: { q1: { noul: flagPositive ? 0.99 : 0.01 } } })));
});

const firstRun = await land();
assert.equal(firstRun.outcome, 'merged');
assert(firstRun.agents.includes('ledger-7-' + first.name));
assert(fs.existsSync(cacheFile));

// Identical retry hits cache (0 ledger turns) and logs cache_reason.
const hitRun = await land();
assert.equal(hitRun.outcome, 'merged');
assert(!hitRun.agents.includes('ledger-7-' + first.name));
assert(hitRun.trace.some(r => r.outcome === 'reused' && r.cache === 'hit' && r.cache_reason === 'all-inputs-match'));

// Same diff, NEW flag appears -> cache MISS on flags, reviewer rules on F1!
flagPositive = true;
const flagMiss = await land();
assert.equal(flagMiss.outcome, 'merged');
assert(flagMiss.agents.includes('ledger-7-' + first.name));
assert(flagMiss.agents.includes('rule-7-' + first.name));
assert(flagMiss.trace.some(r => r.outcome === 'cache-miss' && r.cache_reason === 'flags'));

// Principles digest changes -> cache MISS on principles.
fs.writeFileSync(principles, origPrinciples + '\n<!-- changed -->\n');
const princMiss = await land();
assert.equal(princMiss.outcome, 'merged');
assert(princMiss.agents.includes('ledger-7-' + first.name));
assert(princMiss.trace.some(r => r.outcome === 'cache-miss' && r.cache_reason === 'principles'));

// Second reviewer does not reuse the first reviewer's cached entry.
fs.writeFileSync(principles, origPrinciples);
await land();
process.env.SEAT_MODELS_PATH = seatFile(m => m.reviewers = [first, second]);
const otherSeat = await land();
assert.equal(otherSeat.outcome, 'merged');
assert(!otherSeat.agents.includes('ledger-7-' + first.name));
assert(otherSeat.agents.includes('ledger-7-' + second.name));
assert(otherSeat.trace.some(r => r.reviewer === second.name && r.outcome === 'cache-miss' && r.cache_reason === 'missing'));
""")

    def test_executable_change_forwards_notify_thread_id(self):
        self.journey(r"""
execFileSync(path.join(bin, 'land'), ['7'], {
  cwd: projectPath,
  env: { ...process.env, T3CODE_THREAD_ID: 'lead-thread-123' },
});
const launch = JSON.parse(fs.readFileSync(file('launch'), 'utf8'));
assert.equal(launch.notifyThreadId, 'lead-thread-123');
""")

    def test_merge_status_from_lines_pure(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert = require('node:assert/strict');
const { mergeStatusFromLines } = loadScenarioTs(path.join(wfDir, 'land.ts'));
const fullSha = 'a'.repeat(40);
const mergeStep = JSON.stringify({ run: 'r1', action: 'land', stage: 'merge', outcome: 'ok', step: 'merge' });
assert.equal(mergeStatusFromLines([mergeStep], 'r1').status, 'merged');
assert.equal(mergeStatusFromLines([JSON.stringify({ run: 'r1', action: 'land', stage: 'result', outcome: 'merged', merge_sha: fullSha })], 'r1').status, 'merged');
assert.equal(mergeStatusFromLines([JSON.stringify({ run: 'r1', action: 'owner-override', stage: 'result', outcome: 'approved', merge_sha: fullSha })], 'r1').status, 'merged');
assert.equal(mergeStatusFromLines([JSON.stringify({ run: 'r1', action: 'land', stage: 'result', outcome: 'approved', merge_sha: fullSha })], 'r1').status, 'unmerged');
assert.equal(mergeStatusFromLines([JSON.stringify({ run: 'r1', action: 'owner-override', stage: 'result', outcome: 'approved', merge_sha: 'short' })], 'r1').status, 'unmerged');
assert.equal(mergeStatusFromLines([JSON.stringify({ run: 'r1', action: 'land', stage: 'result', outcome: 'merged' })], 'r1').status, 'unmerged');
assert.equal(mergeStatusFromLines(['{broken r1'], 'r1').status, 'unknown');
assert.equal(mergeStatusFromLines(['"r1"'], 'r1').status, 'unknown');
assert.equal(mergeStatusFromLines(['{broken other'], 'r1').status, 'unmerged');
// Valid merge marker wins over corrupt lines in either line order.
assert.equal(mergeStatusFromLines(['{broken r1', mergeStep], 'r1').status, 'merged');
assert.equal(mergeStatusFromLines([mergeStep, '{broken r1'], 'r1').status, 'merged');
console.log(JSON.stringify({ ok: true }));
""")["ok"])

    def test_suspend_does_not_send_cancel_notice_and_real_end_does(self):
        self.journey(r"""
const payload = { project: 'p', projectPath, repo, prs: [7], override: '', change_id: 'susp-1', notifyThreadId: 'lead-thread-susp' };
flush(); fs.writeFileSync(file('calls'), ''); fs.rmSync(t3SendLog, { force: true });
script.suspendAt = name => name === 'ledger-7-' + first.name;
const suspended = await runUntilSuspended('land', payload);
assert.equal(suspended.suspended, true);
assert(suspended.runId, 'expected generated runId');
assert.equal(threadSends().length, 0, 'agent.try suspend must not fire a bogus cancelled end-notice');
// Completed outcome from T3 onEnd sends nothing extra.
await endOfRun('land', payload, 'completed', suspended.runId);
assert.equal(threadSends().length, 0);
// Real cancel fires end-notice once to notifyThreadId (proving suspend did not burn the reservation).
await endOfRun('land', payload, 'cancelled', suspended.runId);
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread-susp');
assert.match(threadSends()[0].body, /ended: cancelled/);
// Unexpected failure also sends one end-notice.
fs.rmSync(t3SendLog, { force: true });
const failPayload = { ...payload, change_id: 'fail-1' };
await endOfRun('land', failPayload, 'failed', 'fail-run-1');
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread-susp');
assert.match(threadSends()[0].body, /ended: failed/);
// Drive a real land run through merge and suspend before receipt; cancel/fail must send zero retry notices.
script.suspendAt = null;
script.suspendStepAt = name => name === 'receipt';
fs.writeFileSync(file('calls'), ''); fs.rmSync(t3SendLog, { force: true });
const postMerge = await runUntilSuspended('land', { ...payload, change_id: 'pm-1' });
assert.equal(postMerge.suspended, true);
assert(postMerge.runId);
const pmTrace = log().filter(r => r.run === postMerge.runId);
assert(pmTrace.some(r => r.action === 'land' && r.stage === 'merge' && r.outcome === 'ok' && r.step === 'merge'));
assert(!pmTrace.some(r => r.stage === 'result'));
await endOfRun('land', { ...payload, change_id: 'pm-1' }, 'cancelled', postMerge.runId);
await endOfRun('land', { ...payload, change_id: 'pm-1' }, 'failed', postMerge.runId);
assert.equal(threadSends().length, 0, 'real merge-step-ok without receipt must suppress non-merge retry notice');
script.suspendStepAt = null;
// Non-ENOENT action log read error must warn merge status unknown and persist fallback row to workflows.jsonl.
const savedXdg = process.env.XDG_STATE_HOME;
const badState = path.join(tmpRoot, 'bad-state');
fs.mkdirSync(path.join(badState, 'coordinator', 'actions.jsonl'), { recursive: true });
process.env.XDG_STATE_HOME = badState;
fs.rmSync(t3SendLog, { force: true });
try {
  await endOfRun('land', { ...payload, change_id: 'eisdir-1' }, 'failed', 'eisdir-run-1');
  assert.equal(threadSends().length, 1);
  const body = threadSends()[0].body;
  assert.match(body, /merge status unknown \(read-error:EISDIR\)/);
  assert.match(body, /check GitHub before retrying/);
  assert.doesNotMatch(body, /run did not complete before merge/);
  const wfRows = fs.readFileSync(path.join(badState, 'agent-ops', 'workflows.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  const fallback = wfRows.find(r => r.action === 'end-notice' && r.run === 'eisdir-run-1');
  assert(fallback, JSON.stringify(wfRows));
  assert.equal(fallback.merged, 'unknown');
  assert.equal(fallback.merge_lookup_error, 'read-error:EISDIR');
  assert.equal(fallback.action_log_error, 'EISDIR');
  assert.match(fallback.summary, /merge status unknown \(read-error:EISDIR\)/);
  assert.match(fallback.summary, /check GitHub before retrying/);
  assert.doesNotMatch(fallback.summary, /run did not complete before merge/);
} finally {
  process.env.XDG_STATE_HOME = savedXdg;
}
""")


class ReviewRecord(unittest.TestCase):
    """The pure functions of change/review.ts. No workflow, repository or model."""

    def pure(self, code):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert=require('node:assert/strict');
const R=globals.__loadHarnessFile('change/review.ts');
const intent={repo:'cartwmic/scratch',source:'owner',lines:['1. One.','2. Two.'],exclusions:['None.'],
 plane:'Plane: AGENT-467',design:'design: reviewed design-1',exceptions:[]};
const [a,b]=[{name:'astra',model:'m1'},{name:'nova',model:'m2'}];
const empty={repo:intent.repo,pr:7,rounds:[],findings:[],marks:{}};
const at=(head,text='text')=>({head:head.repeat(40),fork:'f'.repeat(40),intent:text,run:'run-'+head});
const done=(seat,extra={})=>({...seat,executedModel:seat.model,kind:'full',covered:[],fits:true,fitsReason:'yes',...extra});
const found={key:'line-1',where:'price.py:1',breaks:'It loses a space.',serious:false};
const mark=(kind,reason='because',card='')=>({mark:kind,reason,at:'2026-12-22T00:00:00Z',card});
const open=(record,head='a',text='text',seats=[a,b])=>R.openReasons(record,head.repeat(40),text,seats);
""" + code + "\nconsole.log(JSON.stringify({ok:true}));")["ok"])

    def test_a_record_is_complete_only_when_every_reviewer_finished_and_every_finding_is_marked(self):
        self.pure(r"""
same(open(null),['there is no review']);
let record=R.newRound(empty,at('a'));
same(open(record),['astra has not finished','nova has not finished']);
record=R.addReview(record,1,done(a),[found,found]);
same(record.findings.map(f=>f.id),['1-astra-1','1-astra-2']);
assert.equal(R.addReview(record,1,done(a),[found]),record,'a repeated answer adds nothing');
same(open(record),['nova has not finished','1-astra-1 is not marked','1-astra-2 is not marked']);
record=R.addReview(record,1,done(b,{fits:false,fitsReason:'no'}),[]);
record=R.addMark(record,'1-astra-1',mark('declined'));
record=R.addMark(record,'1-astra-2',mark('follow-up'));
same(open(record),[],'what a reviewer thinks of the work is not a reason');
assert.match(open(record,'b')[0],/last review is for a{9}, not b{9}/);
assert.match(open(record,'a','other')[0],/earlier approved text/);
same(open(record,'a','text',[a,{...b,model:'m3'}]),['nova has not finished'],'another model has not reviewed');
record.marks['1-astra-1'].reason=' ';
same(open(record),['1-astra-1 is declined without a reason']);
for(const [id,bad] of [['9-astra-1',mark('declined')],['1-astra-1',mark('ignored')],['1-astra-1',mark('declined',' ')],['1-astra-1',mark('follow-up','')]])
 assert.throws(()=>R.addMark(record,id,bad));
""")

    def test_a_fix_needs_a_later_round(self):
        self.pure(r"""
let record=R.addReview(R.addReview(R.newRound(empty,at('a')),1,done(a),[found]),1,done(b),[]);
assert.equal(R.newRound(record,at('a')),record,'nothing new to review on this head');
record=R.addMark(record,'1-astra-1',mark('fixed',''));
same(open(record),['1-astra-1 is marked fixed but not rechecked']);
record=R.newRound(record,at('b'));
for(const seat of [a,b]){
 const todo=R.assignment(record,seat);
 assert.equal(todo.since.head,'a'.repeat(40));
 same(todo.fixed.map(f=>f.id),['1-astra-1']);
}
record=R.addReview(record,2,done(a,{kind:'fixes'}),[]);
same(open(record,'b'),['nova has not finished']);
record=R.addReview(record,2,done(b,{kind:'fixes'}),[{...found,breaks:'Still broken.'}]);
same(open(record,'b'),['2-nova-1 is not marked']);
// Marked fixed without a new commit: the same head gets another round.
record=R.newRound(R.addMark(record,'2-nova-1',mark('fixed','')),at('b'));
assert.equal(record.rounds.length,3);
same(R.assignment(record,a).fixed.map(f=>f.id),['2-nova-1']);
""")

    def test_a_reviewer_that_never_finished_reads_the_whole_change(self):
        self.pure(r"""
let record=R.addReview(R.newRound(empty,at('a')),1,done(a),[found]);
record=R.newRound(R.addMark(record,'1-astra-1',mark('fixed','')),at('b'));
assert.equal(R.assignment(record,a).since.head,'a'.repeat(40));
assert.equal(R.assignment(record,b).since,undefined);
same(R.assignment(record,b).fixed.map(f=>f.id),['1-astra-1']);
// A changed intent starts everyone again.
record=R.newRound(R.addReview(record,2,done(a),[]),at('b','new'));
assert.equal(R.assignment(record,a).since,undefined);
same(R.lineKeys(intent).slice(0,4),['line-1','line-2','exclusion-1','principle-1']);
assert.equal(R.lineKeys(intent).at(-1),'principle-16');
""")

    def test_owner_questions_name_the_exact_risk(self):
        self.pure(r"""
let record=R.addReview(R.newRound(empty,at('a')),1,done(a,{fits:false,fitsReason:'It drops\nline 2.'}),[found]);
const ask=R.markQuestion(record,'1-astra-1',mark('declined'));
assert.match(ask.key,/^land-finding-cartwmic\/scratch#7-1-astra-1-2026/);
assert.match(ask.decision,/It loses a space\. The lead says: because/);
assert.notEqual(ask.key,R.markQuestion(record,'1-astra-1',{...mark('declined'),at:'2026-12-22T00:00:01Z'}).key,'asking again is a new card');
const fits=R.fitsQuestion(record);
assert(fits.key.endsWith('@'+'a'.repeat(40)));
assert.match(fits.decision,/astra: It drops line 2\./);
same(R.leftOpen(R.addMark(record,'1-astra-1',mark('declined')),'declined'),['#7: It loses a space. (because)']);
""")


if __name__ == "__main__":
    unittest.main()
