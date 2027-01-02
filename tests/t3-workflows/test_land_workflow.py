"""Run the native land definition in the repository workflow harness with isolated Git, T3 and service fixtures."""
from pathlib import Path
import json
import subprocess
import unittest

from harness_lib import run_harness

READ_REPLY = r"""IFS= read -r out && IFS= read -r err && IFS= read -r rc || exit 1
printf '%b' "$out"
printf '%b' "$err" >&2
exit "${rc:-1}"
"""


class BackendReply(unittest.TestCase):
    def test_reply_encodes_two_lines_then_status(self):
        from land_backend import reply

        self.assertEqual(reply("a\\n\n", "\x007\n\\c", 23), r"a\\n\n" + "\n" + r"\00007\n\\c" + "\n23\n")
        self.assertEqual(reply("", "", 0), "\n\n0\n")

    def test_complete_reply_preserves_both_streams_and_a_cut_reply_fails(self):
        from land_backend import reply

        out = " \t\n\\c\\n\\0\n☃\x007\n\n"
        err = "stderr without a final newline"
        for data, status, stdout, stderr in [
            (reply(out, err, 3), 3, out, err),
            (reply("", "", 0), 0, "", ""),
            (reply(out, err, 0)[:-1], 1, "", ""),
        ]:
            with self.subTest(data=data):
                result = subprocess.run(["sh", "-c", READ_REPLY], input=data.encode(), capture_output=True, timeout=10)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (status, stdout.encode(), stderr.encode()))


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
  for (const [name, body] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(file(name)), {recursive:true});
    fs.writeFileSync(file(name), body);
  }
  git('add',...Object.keys(files)); git('commit','-qm',branch); git('push','-q','origin',branch);
  return git('rev-parse','HEAD');
}
const sources = {'price.py':"print('a b')\n", 'other':'second\n'};
const head = commit('price',base,sources);
const publishCheck=()=>command('python3','-IB','-c',
 "import pathlib,runpy,sys; runpy.run_path(sys.argv[1])['require_reviewed_build'](pathlib.Path.cwd(),'7',sys.argv[2])",
 path.join(repoRoot,'scripts/blood_release.py'),head);
const member = commit('additional',base,{'third':'third\n'});
const bin = path.join(scratchHome, '.local/bin');
const installed = path.join(scratchHome, '.local/share/agent-harness');
const ghDirForLand = path.join(tmpRoot, 'github-cli');
const backendScript = path.join(repoRoot,'tests/t3-workflows/land_backend.py');
const backendDir = path.join(tmpRoot, 'land-backend-srv');
fs.mkdirSync(backendDir, {recursive:true});
const backendProc = require('node:child_process').spawn('python3', ['-IS', backendScript, '--serve', backendDir], {stdio:['ignore','pipe','ignore']});
await new Promise((resolve, reject) => {
  let buf = '';
  const done = err => { backendProc.stdout.removeAllListeners(); backendProc.removeAllListeners('exit'); backendProc.removeAllListeners('error'); err ? reject(err) : resolve(); };
  backendProc.stdout.on('data', chunk => { buf += chunk; if (buf.includes('READY\n')) done(); });
  backendProc.once('exit', code => done(Error('land_backend server exited early: ' + code)));
  backendProc.once('error', done);
});
const backendClient = `#!/bin/sh
d=${JSON.stringify(backendDir)}
id=$$
q="$d/q.$id"
r="$d/r.$id"
mkfifo "$r" || exit 1
{
  printf '%s\\n%s\\n%s\\n%s\\n' "\${0##*/}" "$PWD" "$PPID" "$#"
  for a in "$@"; do printf '%s\\0' "$a"; done
  if [ "\${0##*/}" = plane-item ] && [ "\${1:-}" = comment ]; then cat; fi
} > "$q"
printf '%s\\n' "$id" > "$d/req"
exec < "$r" || exit 1
` + """ + json.dumps(READ_REPLY) + r""";
const writeClient = to => { fs.mkdirSync(path.dirname(to), {recursive:true}); fs.writeFileSync(to, backendClient); fs.chmodSync(to, 0o755); };
writeClient(path.join(ghDirForLand,'gh'));
fs.mkdirSync(bin,{recursive:true});
fs.writeFileSync(path.join(bin,'shartifact-publish'),'#!/bin/sh\ncat >"'+scratchHome+'/decision-record"\necho https://shartifacts.example.org/view/record\n',{mode:0o755});
const checkQuestion=(...visible)=>{
 const card=JSON.parse(fs.readFileSync(file('decision')));
 const published=fs.readFileSync(path.join(scratchHome,'decision-record'),'utf8');
 for(const text of visible) assert(card.readerText.includes(text),text+' missing from '+card.readerText);
 for(const text of [card.decision,card.background,card.recommendation,...card.choices.map(c=>c.description),...visible])
   assert(published.includes(text),text+' missing from '+published);
};
process.env.SEAT_MODELS_BIN='/bin/false';
for (const name of ['t3','plane-item']) writeClient(path.join(bin,name));
for (const name of ['comment-sync','change','land','public-text-check','agent-refuse']) copy(path.join(repoRoot,'dot_local/bin/executable_'+name),path.join(bin,name));
for (const name of ['change','agent_check','design-principles.md']) fs.cpSync(path.join(harnessDir,name),path.join(installed,name),{recursive:true});
for (const name of ['hooks/pr_plane_key.py','hooks/parity_table.py','hooks/shartifact_vouch_gate.py','canonical/skills/auditing-obligations/scripts/authors.py','seats/load-bars.ts','seats/load-seat-models.ts','workflow_clients/land-io.ts','workflow_clients/land-ready.ts','workflow_clients/words_check.py','workflow_clients/reviewer_read.py']) copy(path.join(harnessDir,name),path.join(installed,name));
for(const app of ['claude','codex','agy']){
 const stub=path.join(bin,app);
 fs.writeFileSync(stub,`#!/usr/bin/env python3
import json,pathlib,sys,subprocess
root=pathlib.Path(__file__).parent
text=sys.stdin.read()
if sys.argv[0].endswith("agy"): text=json.loads(text)["message"]["content"]
data=json.loads(text.split("\\n\\nINPUT:\\n")[-1])
prompt=" ".join(sys.argv[1:]) if sys.argv[0].endswith("claude") else text.split("\\n\\nINPUT:")[0]
assert "An applicable owner approval counts." in prompt and "An agent order or opinion does not." in prompt
if data["proof"]=="agent order": subprocess.run(["node",root/"compete.cjs"],check=True)
with (root/"checks").open("a") as log: print(json.dumps([sys.argv,data]),file=log)
if data["proof"]=="save failure": pathlib.Path((root/"gap").read_text()).touch()
if data["proof"]=="offline": sys.exit(1)
reply=json.dumps({"agreed":data["proof"]=="price.py:1" or (data["proof"]=="owner decision" and data["reason"]=="Risk approved"),"reason":"Checked the reference."})
if sys.argv[0].endswith("codex"): pathlib.Path(sys.argv[sys.argv.index("-o")+1]).write_text(reply)
elif sys.argv[0].endswith("claude"): print(json.dumps({"result":reply}))
else: print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":reply}},separators=(",",":")))
`,{mode:0o755});
}
// the personal render of the table: every class, so only the template marks go
fs.writeFileSync(path.join(installed,'public-text-classes.json'),fs.readFileSync(path.join(harnessDir,'public-text-classes.json.tmpl'),'utf8').replace(/\{\{.*?\}\}/g,''));
copy(path.join(wfDir,'decision.ts'),path.join(scratchHome,'.t3/workflows/decision.ts'));
for (const name of ['land-evidence.py','land-flag.py','notice_delivery.py','card_story.py']) copy(path.join(harnessDir,'workflow_clients',name),path.join(clients,name));
Object.assign(process.env,{PATH:bin+':'+ghDirForLand+':'+process.env.PATH,
  MERGE_GATE_WAIT_MS:'5000',AGENT_CHECK_ALLOW_TEST_LOOPBACK:'1',OPENROUTER_API_KEY:'test-land',AGENT_CHECK_DISABLE_OP:'1'});
const server = require('node:http').createServer((req,res)=>{
  let body=''; req.on('data',chunk=>body+=chunk);
  req.on('end',()=>res.end(JSON.stringify({model:JSON.parse(body).model,answers:{q1:{noul:0.99}}})));
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
process.env.OPENROUTER_API_BASE='http://127.0.0.1:'+server.address().port+'/api/v1/systemone';
// The runs that this test stopped part way. The next test runs in this process too. A run left standing would end there, when
// a time limit cuts its call off, and its end notice would take the place of the one that test expects. So each ends here.
const standing=[];
const stepFile = path.join(os.tmpdir(), 'land-step');
const landStep = step => fs.writeFileSync(stepFile, step);
const lastStep = () => fs.readFileSync(stepFile,'utf8');
script.landStep = landStep;
async function endStanding(){
 process.env.MERGE_GATE_READBACK_MS='1'; fs.writeFileSync(file('over'),'');
 if(standing.length) landStep("waiting for interrupted runs to finish");
 await Promise.allSettled(standing);
}
try {
const database=path.join(scratchHome,'.t3/userdata/statev2.sqlite');
process.env.T3CODE_HOME=path.join(scratchHome,'.t3');
fs.mkdirSync(path.dirname(database),{recursive:true});
// The service transcript belongs to this test. Read-only views expose just
// the fields selected by the production reader. No T3 tables are mutated.
const alias=path.join(tmpRoot,'project-alias');
fs.symlinkSync(projectPath,alias);
delete process.env.T3CODE_THREAD_ID;
delete process.env.CHANGE_SILENT_NOTICE;
const sql = text => command('sqlite3','-bail',database,text);
sql(`
PRAGMA journal_mode=WAL;
CREATE TABLE transcript(kind TEXT, event TEXT);
CREATE VIEW projection_projects AS SELECT 'p' project_id, '${alias}' workspace_root, NULL deleted_at;
CREATE VIEW auth_sessions AS SELECT 'device' session_id, 'mobile' client_device_type, NULL revoked_at
 UNION ALL SELECT 'desktop-device','desktop',NULL;
CREATE VIEW workflow_runs AS SELECT event->>'$.id' run_id, 'decision' workflow, coalesce(event->>'$.status','completed') status,
 event->>'$.request' input_json,event->>'$.result' result_json,event->>'$.request.key' idempotency_key FROM transcript WHERE kind='decision'
 UNION ALL SELECT event->>'$.id','review','completed',event->>'$.request',NULL,NULL FROM transcript WHERE kind='review';
CREATE VIEW workflow_steps AS SELECT event->>'$.id' run_id,coalesce(event->>'$.name','decision') name,kind,
 '2026-12-19T00:01:00Z' started_at,'completed' status,event->>'$.thread' thread_id,event->>'$.turn' turn_id,event->>'$.answer' result_json
 FROM transcript WHERE kind IN ('agent','decision','step');
CREATE VIEW orchestration_v2_projection_runs AS SELECT event->>'$.turn' run_id,event->>'$.thread' thread_id,
 'completed' status,event payload_json FROM transcript WHERE kind='agent';
CREATE VIEW orchestration_v2_projection_run_attempts AS SELECT event->>'$.activeAttemptId' attempt_id,
 event->>'$.thread' thread_id,event->>'$.turn' run_id,'completed' status FROM transcript WHERE kind='agent';
CREATE VIEW orchestration_v2_projection_provider_turns AS SELECT event->>'$.activeAttemptId' run_attempt_id,
 event->>'$.thread' thread_id,'completed' status,json_object('model',event->>'$.providerModel') payload_json FROM transcript WHERE kind='agent';
CREATE VIEW orchestration_v2_projection_messages AS SELECT event->>'$.id' message_id,
 event->>'$.thread' thread_id,event->>'$.role' role,event->>'$.time' created_at,event payload_json FROM transcript WHERE kind='message';
CREATE VIEW orchestration_v2_projection_threads AS SELECT event->>'$.id' thread_id,
 event->>'$.archivedAt' archived_at,event->>'$.deletedAt' deleted_at,coalesce(event->>'$.payload','{}') payload_json FROM transcript WHERE kind='thread';
`);
const event = (kind, obj) => sql("INSERT INTO transcript VALUES('"+kind+"','"+JSON.stringify(obj).replaceAll("'","''")+"')");
const openThread = (id, extra={}) => event('thread', {id, ...extra});
const core = name => globals.__loadHarnessFile('change/'+name+'.ts');
const {hashIntent,question,authorize,verifyIntent}=core('intent');
const R=core('review');
const principlesText=fs.readFileSync(path.join(installed,'design-principles.md'),'utf8');
const {readRecord,addEntry}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
// Replace the record of a PR with this one, entry by entry.
const saveRecord=r=>{
 fs.rmSync(recordDir(r.pr),{recursive:true,force:true});
 const add=entry=>addEntry(repo,r.pr,()=>entry);
 r.rounds.forEach(({reviewers,...at},i)=>{
  const here=item=>item.round===i+1;
  add({type:'round',...at});
  // Without the finding of a doubt, as in a record from before there was one: reading it gives the finding.
  for(const reviewer of reviewers) add({type:'answer',round:i+1,reviewer,findings:r.findings.filter(f=>here(f)&&f.reviewer===reviewer.name&&!f.id.endsWith('-fits')).map(({id,round,reviewer,...f})=>f)});
  for(const [id,{round,...mark}] of Object.entries(r.marks)) if(here({round})) add({type:'mark',id,mark});
 });
};
const recordDir=pr=>path.join(tmpState,'coordinator/reviews',repo.replace('/','-')+'-'+pr);
const record={repo,source:'owner-1',story:{what:'Order search keeps spaces across both files.',happened:'2026-01-01 A large list delayed 3 searches.',his_words:'he has not said anything on this, looked in Main chat and Plane',today:'No fix is proved yet.'},lines:['1. Keep spaces exactly.','2. Include the second file.'],exclusions:['No renames.'],
  digest:{question:'Preserve spaces in both files?',context:'Three searches were delayed and the fix is unproved.'},approve:'Keep spaces',reject:'Leave both files unchanged',
  plane:'Plane: AGENT-467',design:'design: skipped A revert undoes it.',exceptions:[],recommendation:'Yes: one revert undoes it.',card:'card'};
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
const declareNoCI=()=>fs.writeFileSync(path.join(bin,'ci-main-status'),
 "def repos(): return {'sample': {'github': '"+repo+"', 'no_ci': True}}\n");
if (personal) delete record.card;
const initialAnswer=()=>decision('card',question(record),'approve','  approve\n');
const kit=path.join(scratchHome,'.local/share/agent-kit/bin/change');
copy(path.join(repoRoot,'dot_local/share/agent-kit/bin/executable_change'),kit);
const cli = (...args)=>command(kit,...args);
const dir=path.join(tmpState,'coordinator');
const saved=path.join(dir,'intents',record.sha256+'.json');
const initialCards=personal?{}:{[question(record).key]:record.card};
if (proveIntent) {
  assert.match(cli('intent'), /who pays for a false alarm and for a miss.*whether each can be undone.*why acting there is worth it.*use none/);
  assert.deepEqual(JSON.parse(fs.readFileSync(file('intent.json'))).lines,['1. ']);
  fs.writeFileSync(file('intent.json'),JSON.stringify(record));
  if (personal) assert(!cli('intent','intent.json').includes('Card:'));
  else assert.match(cli('intent','intent.json','--ask'),/Card: card/);
  if (!personal) initialAnswer();
  assert.match(cli('verify-intent','intent.json'),new RegExp(record.sha256));
  assert.match(cli('brief'),/1\. Keep spaces exactly\.[^]*Check your diff[^]*The lead checks the whole change[^]*Then run the change once on a real case[^]*Only then run change review[^]*Show a reported fault failing before you repair it/);
  assert.deepEqual(JSON.parse(fs.readFileSync(saved)),record);
  if (!personal) assert.deepEqual(JSON.parse(fs.readFileSync(file('decision-ids'))),initialCards);
  assert.deepEqual(JSON.parse(fs.readFileSync(file('intent.json'))),record);
} else {
  fs.mkdirSync(path.dirname(saved),{recursive:true,mode:0o700});
  if (!personal) { initialAnswer(); fs.writeFileSync(file('decision-ids'),JSON.stringify(initialCards)); }
  for (const target of [file('intent.json'),saved]) fs.writeFileSync(target,JSON.stringify(record,null,2)+'\n',{mode:0o600});
}
const log=()=>fs.readFileSync(path.join(dir,'actions.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
const pin=sha=>({state:'open',title:'Price',head:{sha,repo:{full_name:repo}},base:{ref:'main'},body:[record.plane,'Builder: gpt-4','Intent: '+record.sha256].join('\n')});
let data={base,7:pin(head),8:pin(member),fault:''};
const heads=prs=>prs.map(pr=>data[pr].head.sha);
const flush=()=>fs.writeFileSync(file('snapshot'),JSON.stringify(data));
// What T3 says about these runs. Any other run has ended, and null is one it does not know.
const t3Runs=states=>fs.writeFileSync(file('runs'),JSON.stringify(states));
t3Runs({});
const ended={status:'cancelled',endedAt:'then'}, crashed={status:'paused'}, retired={status:'waiting',retired:true};
const [first,second]=seatModels.reviewers;
const reviewPolicy=path.join(installed,'seats/seats.json');
const setReviewRule=review_rule=>fs.writeFileSync(reviewPolicy,JSON.stringify({...JSON.parse(fs.readFileSync(path.join(harnessDir,'seats/seats.json'))),review_rule}));
process.env.SEATS_POLICY_PATH=reviewPolicy;
setReviewRule(undefined);
const defaultSeats=seatFile(m=>m.reviewers=[first,second]);
process.env.SEAT_MODELS_PATH=defaultSeats;
const defaultMeter=path.join(scratchHome,'.local/share/steward-checks/allowance-check.ts');
fs.mkdirSync(path.dirname(defaultMeter),{recursive:true});
fs.writeFileSync(defaultMeter,`import fs from "node:fs";
const {reviewers}=JSON.parse(fs.readFileSync(process.env.SEAT_MODELS_PATH));
console.log(JSON.stringify({accounts:reviewers.map(r=>r.instanceId)}));`);
const reviewers=()=>JSON.parse(fs.readFileSync(process.env.SEAT_MODELS_PATH)).reviewers;
// A finished review of the PR's current head, as the review workflow leaves it.
const reviewed=(pr,change=r=>r)=>{
 const item=data[pr], intent=/^Intent: (.*)$/m.exec(item.body)?.[1]??'', sha=item.head.sha;
 let result=R.newRound({repo,pr,rounds:[],findings:[],marks:{}},{head:sha,fork:base,intent,run:'review-run'});
 for(const seat of reviewers()) result=R.addReview(result,1,answerOf(seat),[]);
 saveRecord(change(result));
};
const note=(extra={})=>({key:'principle-1',where:'price.py:1',breaks:'It loses a space.',happens:'Somebody prices a name with two spaces.',serious:false,already:false,...extra});
const mark=(kind,extra={})=>({mark:kind,...(kind==='declined'?{proof:'price.py:1'}:{}),reason:'It is meant to.',at:'2026-12-22T00:00:00Z',card:'',...extra});
// The last round again, with one finding from the first reviewer.
const answerOf=(seat,extra={})=>({name:seat.name,model:seat.model,executedModel:seat.model,kind:'full',covered:[],skipped:[],fits:true,fitsReason:'',...extra});
const withFinding=(extra={})=>r=>{
 const [seat]=reviewers();
 const last=r.rounds.at(-1);
 return R.addReview({...r,rounds:[{...last,reviewers:last.reviewers.filter(x=>x.name!==seat.name)}]},1,answerOf(seat),[note(extra)]);
};
const marked=(kind,extra={},finding={})=>r=>R.addMark(withFinding(finding)(r),'1-'+first.name+'-1',mark(kind,extra));
// These reviewers say that the work does not fit, each with this mark on the doubt, or none.
const doubt=seat=>'1-'+seat.name+'-fits';
const doubted=(...rows)=>r=>rows.reduce((all,[seat,kind])=>{
 const next=R.addReview(all,1,answerOf(seat,{fits:false,fitsReason:seat.name+' misses line 2.'}),[]);
 const confirmation={reviewer:seat.name,model:seat.model,agreed:true,reason:'Evidence verified'};
 return kind?R.addMark(next,doubt(seat),mark(kind,kind==='declined'?{confirmation}:{})):next;
},r);
const openDoubt=(id,why)=>'one reviewer says #7 does not fit ('+why+'). Run change settle 7 '+id+' with fixed, wrong or cut';
// What a reviewer says: by default a row for every key it was asked for and no finding.
let says=()=>({});
script.reply=(name,opts)=>{
 // A first look goes on in the reviewer's own chat too, so only the name says whether it is asked again.
 const again=name.endsWith('-again');
 const thread=opts.thread?.threadId||'thr-'+(threadSeq+1);
 const seat=reviewers().find(item=>name.replace(/-again$/,'').replace(/-full$/,'')==='review-'+item.name);
 const {fault='',...said}=process.env.SEAT_MODELS_PATH===defaultSeats && seat.name===second.name ? {} : says(seat.name,opts.brief,again); // fault steers the T3 stand-in and is no part of the answer
 event('agent',{id:curRunId,name,thread,turn:curRunId+name,
  ...JSON.parse(command('python3',path.join(repoRoot,'tests/t3-workflows/land_backend.py'),seat.model,fault))});
 const since=opts.brief.indexOf('This change was reviewed before');
 const fixes=[...opts.brief.slice(Math.max(0,since)).matchAll(/^(\d+-[a-z0-9-]+-(?:\d+|fits)): /gm)].map(m=>m[1]);
 const keys=since>=0?fixes:[...R.lineKeys(record,principlesText),...fixes];
 return {findings:[],rows:keys.map(key=>({key,checked:'read it'})),fits:true,fitsReason:'',...said};
};
// change review, then the workflow it starts.
async function review(pr=7,env={}){
 landStep('starting review for '+pr);
 flush();
 execFileSync(kit,['review',String(pr)],{cwd:projectPath,env:{...process.env,...env}});
 fs.rmSync(t3SendLog,{force:true});
 const payload=JSON.parse(fs.readFileSync(file('launch')));
 const id='review-'+(++seq);
 landStep('running review '+id);
 const out=await going('review',payload,id);
 const record=readRecord(repo,pr);
 // Every notice says that the full review has finished exactly when it has.
 same(/The full review has finished\./.test(out.result.summary),out.result.outcome==='reviewed'&&!record.rounds.at(-1).look);
 return {...out.result,agents:out.calls.map(c=>({name:c.name,...c.opts})),sends:threadSends(),trace:log().filter(r=>r.change_id===payload.change_id),record};
}
let seq=0;
// Run a workflow. T3 lists it as running meanwhile, unless the test says otherwise.
async function going(name,payload,id){
 const list=change=>{ const all=JSON.parse(fs.readFileSync(file('runs'))); change(all); t3Runs(all); };
 list(all=>all[id]??={status:'running'});
 const out=await runAsync(name,payload,id);
 list(all=>{ if(all[id]?.status==='running') delete all[id]; });
 return out;
}
// Where a kill can cut land off: before this gh call, counted from the start, or right after it.
const cuts={start:['pulls/7',1],taking:['show',1],load:['/issues/',1],compose:['commits/main',2],integration:['--head',1],'full-ci':['check-runs',1],'publish-status':['statuses/',1],'last-pin':['pulls/7',1,false,'/issues/7/'],'last-look':['/issues/7/',3],merge:['commits/main',3],sent:['merge',1,true]};
// Start a run that stops at this step or reviewer, as T3 then lists it. `resume` lets it go on from there.
// Inside land's one step the stop is a gh or t3 call that never answers, unless `answer` lets it: what a killed T3 leaves.
async function stopAt(name,workflow,prs=[7],extra={}){
 landStep('waiting for '+name);
 const stopped=await pauseAt(name,workflow,prs,extra);
 landStep('stopped at '+name);
 return stopped;
}
async function pauseAt(name,workflow,prs,extra){
 flush(); script.replayJournal=null;
 if(workflow==='land'&&cuts[name]){
  const id='cut-'+(++seq), [text,count,after,following]=cuts[name];
  const payload={project:'p',projectPath,repo,change_id:id,notifyThreadId:'lead-thread',prs,heads:heads(prs),override:'',...(prs.length>1&&{ready:true}),...extra};
  fs.writeFileSync(file('calls'),''); fs.rmSync(file('held'),{force:true});
  fs.writeFileSync(file('cut'),JSON.stringify({id,text,count,after:!!after,following}));
  const rest=going('land',payload,id); standing.push(rest);
  let watch;
  const reached=new Promise(done=>{
   const look=()=>{ if(fs.existsSync(file('held'))) done(true); };
   watch=fs.watch(path.dirname(file('held')),look);
   look(); // The backend may have moved the file before the watcher was ready.
  });
  try { assert(await Promise.race([reached,rest.then(()=>fs.existsSync(file('held')))]),name+' was not reached'); } finally { watch.close(); }
  return {workflow,payload,id,journal:{},answer:()=>{ landStep('answering '+name); fs.writeFileSync(file('go-'+id),''); return rest; }};
 }
 script.suspendAt=script.suspendStepAt=at=>at===name;
 const change_id='stopped-'+(++seq);
 const payload={project:'p',projectPath,repo,change_id,notifyThreadId:'lead-thread',...(workflow==='land'?{prs,heads:heads(prs),override:'',...extra}:{pr:prs[0]})};
 const run=await going(workflow,payload,change_id).catch(error=>{ if(!error?.suspended) throw error; });
 assert(!run,JSON.stringify(run));
 script.suspendAt=script.suspendStepAt=null;
 t3Runs({[change_id]:{status:'waiting'}});
 return {workflow,payload,id:change_id,journal:script.journal};
}
async function resume(run){
 landStep("resuming "+run.id);
 script.replayJournal=run.journal; fs.writeFileSync(file('calls'),''); fs.rmSync(t3SendLog,{force:true});
 const {result}=await going(run.workflow,run.payload,run.id);
 script.replayJournal=null;
 return {...result,sends:threadSends(),trace:log().filter(r=>r.change_id===run.payload.change_id)};
}
// Change what GitHub has while a run stands still.
const github=change=>{ const all=JSON.parse(fs.readFileSync(file('snapshot'))); change(all); fs.writeFileSync(file('snapshot'),JSON.stringify(all)); };
const calls=()=>fs.readFileSync(file('calls'),'utf8').split('\n').filter(Boolean).map(JSON.parse);
const mainThread='a6ef7baf-c273-4a3e-91f8-535cef4d7aaf';
const appendRow=row=>fs.appendFileSync(path.join(dir,'actions.jsonl'),JSON.stringify(row)+'\n');
const plane=()=>fs.existsSync(file('plane'))?fs.readFileSync(file('plane'),'utf8').trim().split('\n').map(JSON.parse):[];
const threadSends=()=>sends().map(s=>({thread:s.args[2],body:s.stdin,...(s.full&&{full:s.full})}));
// `change` edits the finished review land finds. Only plain land starts a run with several PRs. null leaves the record that is there.
async function land(fault='',prs=[7],override='',{change=r=>r,...extra}={}){
 landStep('starting land for '+prs);
 data.fault=fault; flush(); fs.writeFileSync(file('calls'),''); fs.rmSync(t3SendLog,{force:true}); fs.rmSync(file('plane'),{force:true});
 if(change) for(const pr of prs) reviewed(pr,change);
 const id='attempt-'+(++seq);
 landStep('running land '+id);
 const out=await going('land',{project:'p',projectPath,repo,prs,heads:heads(prs),override,change_id:id,...(prs.length>1&&{ready:true}),...extra},id);
 const trace=log().filter(r=>r.change_id===id);
 assert.equal(trace.filter(r=>r.stage==='result').length,1,JSON.stringify(trace));
 assert.equal(out.calls.length,0,'land asks no model');
 if (out.result.outcome==='refused' && !['race','merge-timeout','merge-refused'].includes(fault)) assert(!calls().some(args=>args[1]==='merge'));
 return { ...out.result,trace,sends:threadSends() };
}
const reject=async(fault,match,prs,override,extra)=>{
 const result=await land(fault,prs,override,extra);
 assert.equal(result.outcome,'refused',JSON.stringify(result)); assert.match(result.summary,match);
 return result;
};
"""
END = r"""
console.log(JSON.stringify({ok:true}));
} finally { await endStanding(); server.close(); backendProc.kill(); }
});
"""

# What main did, what the PR did, how the author settled the merge, and who reads what after it.
MERGES = r"""
const text=(first,last)=>[first,'two','three','four','five','six','seven','eight',last,''].join('\n');
const shared=commit('shared',base,{'price.py':text('one','nine')});
const write=(name,body)=>{ fs.writeFileSync(file(name),body); git('add',name); };
const drop=name=>git('rm','-q','-f',name), move=name=>git('mv','price.py',name), edit=(...ends)=>write('price.py',text(...ends));
const take=side=>{ git('checkout','-q','--'+side,'price.py'); git('add','price.py'); };
const merges={
 'main deleted it, kept':[()=>drop('price.py'),()=>edit('ours','nine'),()=>git('add','price.py'),'whole'],
 'PR deleted it, still deleted':[()=>edit('main','nine'),()=>drop('price.py'),()=>drop('price.py'),'whole'],
 "PR deleted it, main's taken back":[()=>edit('main','nine'),()=>drop('price.py'),()=>git('add','price.py'),'whole'],
 'PR renamed it, main deleted it':[()=>drop('price.py'),()=>move('cost.py'),()=>git('add','cost.py'),'whole'],
 'two new names':[()=>move('value.py'),()=>move('cost.py'),()=>{ drop('price.py'); drop('value.py'); git('add','cost.py'); },'whole'],
 "the PR's side":[()=>edit('main','nine'),()=>edit('ours','nine'),()=>take('ours'),'whole'],
 "main's side":[()=>edit('main','nine'),()=>edit('ours','nine'),()=>take('theirs'),'whole'],
 'no conflict, edited by hand':[()=>edit('main','nine'),()=>edit('one','ours'),()=>edit('main','by hand'),'fixes'],
 'no conflict, main renamed it':[()=>move('value.py'),()=>edit('one','ours'),null,'nobody'],
};
// The PR's head before and after main was merged in.
let made=0;
const mergedAs=name=>{
 const n='case-'+(++made), [theirs,ours,settle,want]=merges[name];
 const on=(branch,change)=>{ git('switch','-q','-c',branch,shared); change(); git('commit','-qm',branch); git('push','-q','origin',branch); return git('rev-parse','HEAD'); };
 const last=on(n,ours), main=on(n+'-main',theirs);
 git('switch','-q',n);
 let clean=true;
 try { git('merge','-q','--no-commit','--no-ff',main); } catch { clean=false; }
 assert.equal(clean,want!=='whole',name);
 settle?.(); git('commit','-qm','merge main'); git('push','-q','origin',n);
 return {main,last,now:git('rev-parse','HEAD')};
};
"""


class Land(unittest.TestCase):
    # `plain` is `land` without a number, `started` the run it started, and `run` that run.
    PLAIN = r"""
const add=(pr,files={['file-'+pr]:pr+'\n'})=>data[pr]=pin(commit('pr-'+pr,base,files));
const plain=(...args)=>{
 flush(); for(const name of ['launch','decision']) fs.rmSync(file(name),{force:true}); fs.writeFileSync(file('calls'),'');
 try { return execFileSync(path.join(bin,'land'),args,{cwd:projectPath,encoding:'utf8',stdio:'pipe'}).trim().split('\n'); } catch(error) { throw Error(error.stderr); }
};
const started=()=>fs.existsSync(file('launch'))?JSON.parse(fs.readFileSync(file('launch'))):null;
const run=()=>{ const {prs,heads,ready}=started(); return land('',prs,'',{change:null,heads,ready}); };
"""

    def journey(self, code, repo="cartwmic/dotfiles", *, prove_intent=False):
        self.assertTrue(run_harness(self._testMethodName, f"const landRepo='{repo}', proveIntent={str(prove_intent).lower()};\n" + SETUP + code + END)["ok"])

    def test_release_requires_ci_ok_from_the_cancelled_mac_suite(self):
        self.journey(r"""
const releaseGate=require(path.join(clients,'land-ready.ts')).landReady({repo, projectPath});
const releasePin={pr:7,head};
reviewed(7);
data.macSuite=71; flush();
publishCheck();
await assert.rejects(releaseGate.ci(releasePin,null,[releasePin],0),/mise-tests/);
data.macSuite=72; flush();
assert.throws(publishCheck,/mise-tests/);
data.macSuite=71; data.macResult='failure'; flush();
assert.throws(publishCheck,/mise-tests/);
""")

    def test_private_mac_verdict(self):
        self.journey(r"""
const owner={id:8123}, source={full_name:repo,owner};
const merge=git('commit-tree',git('rev-parse',head+'^{tree}'),'-p',base,'-p',head,'-m','merge');
git('push','-q','origin',merge+':refs/pull/7/merge');
Object.assign(data[7],{number:7,user:owner,merge_commit_sha:merge,base:{ref:'main',repo:source,sha:base},
 head:{ref:'price',repo:source,sha:head}});
const run={id:33,run_number:91,run_attempt:2,path:'.github/workflows/ci.yml',event:'pull_request',head_sha:head,
 head_branch:'price',head_repository:source,actor:owner,triggering_actor:owner,status:'in_progress',
 pull_requests:[{number:7,base:{sha:base},head:{sha:head}}]};
const job={id:44,name:'mise-tests',run_id:33,run_attempt:2,head_sha:head,status:'queued',conclusion:null,
 labels:['macos-15-intel'],runner_id:0,runner_name:'',runner_group_id:0,runner_group_name:'',steps:[],
 created_at:'2020-12-28T18:59:07Z',completed_at:'2020-12-28T19:14:09Z'};
data.mini={repository:source,account:owner.id,run,job};
const worker=path.join(bin,'mini-worker');
let target=7;
const invoke=(exit=0,extra='')=>{
 flush();
 for(const name of ['ran','sent','pending'])fs.rmSync(file(name),{force:true});
 fs.writeFileSync(worker,'#!/bin/sh\nset -eu\ntest -z "${GH_TOKEN:-}${OPENROUTER_API_KEY:-}" || exit 9\nif test "$1" = check-origin; then test ! -f bad-origin; exit; fi\necho "$@" > ran\n'+extra+'\necho "mini complete $2 $MINI_CONTEXT $MINI_PENDING_ID"\nexit '+exit+'\n',{mode:0o755});
 return require('node:child_process').spawnSync(process.execPath,['--experimental-strip-types',path.join(clients,'land-ready.ts'),'mini-test',String(target)],
 {cwd:projectPath,encoding:'utf8',env:{...process.env,GH_TOKEN:'fixture'}});
};
const refused=(match)=>{
 const r=invoke(); assert.notEqual(r.status,0,r.stdout); assert.match(r.stderr,match);
 assert(!fs.existsSync(file('ran')) && !fs.existsSync(file('sent')));
};
refused(/no review/);
reviewed(7);
fs.writeFileSync(file('bad-origin'),'');
refused(/trusted dotfiles/);
assert(!fs.existsSync(file('pending')));
fs.unlinkSync(file('bad-origin'));
refused(/15 minutes/);
assert(!fs.existsSync(file('pending')));
Object.assign(job,{status:'completed',conclusion:'success'}); refused(/15 minutes/);
job.conclusion='failure'; refused(/15 minutes/);
job.conclusion='cancelled';
data.mini.external=true; refused(/15 minutes/); data.mini.external=false;
job.steps=[{}]; refused(/15 minutes/); job.steps=[];
data.mini.account=1; refused(/owner/); data.mini.account=owner.id;
data.mini.repository={...source,full_name:'other/dotfiles'}; refused(/owner/);
for (const id of [null,0,-1,1.5,'8123',8124]) {
 data.mini.repository={...source,owner:{id}}; refused(/owner/);
}
data.mini.repository=source;
data[7].head.repo={full_name:'fork/dotfiles',owner}; refused(/same-repo/); data[7].head.repo=source;
data[7].merge_commit_sha=member; refused(/merge/i); data[7].merge_commit_sha=merge;
job.run_attempt=1; refused(/job/i); job.run_attempt=2;
job.runner_id=12; refused(/15 minutes/); job.runner_id=0;
const created=job.created_at; job.created_at=new Date().toISOString(); refused(/15 minutes/); job.created_at=created;
data.mini.statuses=[{context:'mini/mise-tests/33/2'}]; refused(/already/); data.mini.statuses=[];
const aggregate={name:'ci-ok',run_id:33,run_attempt:2,head_sha:head,status:'completed',conclusion:'timed_out'};
data.mini.aggregate=[aggregate]; refused(/ci-ok/);
data.mini.aggregate=[]; run.status='completed'; refused(/ci-ok/);
run.status='in_progress';
data.mini.aggregate=[{...aggregate,status:'in_progress',conclusion:null}];
const expired=invoke(0,"sed 's/\"in_progress\"/\"completed\"/g' snapshot > closed && mv closed snapshot");
assert.notEqual(expired.status,0);
assert.match(expired.stderr,/ci-ok/);
assert.equal(sentState(),'error');
function sentState(){return JSON.parse(fs.readFileSync(file('sent'))).state;}
for(const fake of ["exit 0", "echo mini complete wrong; exit 0"]) {
 const incomplete=invoke(0,fake);
 assert.notEqual(incomplete.status,0);
 assert.equal(sentState(),'error');
}
const ok=invoke();
assert.equal(ok.status,0,ok.stderr);
assert.equal(fs.readFileSync(file('ran'),'utf8').trim(),'test '+merge+' '+base);
const sent=()=>JSON.parse(fs.readFileSync(file('sent')));
assert.deepEqual(sent(),{creator:owner,state:'success',context:'mini/mise-tests/33/2',description:'reviewed '+merge+' job 44'});
const auto=require(path.join(clients,'land-ready.ts')).landReady({repo,projectPath});
const watch=(wait)=>auto.ci({pr:7,head},{names:['ci-ok'],strict:true},[],wait);
for(const name of ['ran','sent','pending'])fs.rmSync(file(name),{force:true});
data.mini.watch=true; flush();
await assert.rejects(watch(0),/Not finished/);
assert(!fs.existsSync(file('pending')));
await watch(30000);
assert.equal(sent().state,'success');
assert.equal(fs.readFileSync(file('ran'),'utf8').trim(),'test '+merge+' '+base);
const previous={...sent(),state:'failure',context:'mini/mise-tests/33/1',description:'reviewed '+merge+' job 11'};
data.mini.history={[merge]:[previous]}; flush();
await assert.rejects(watch(0),/Mini tests failed.*new commit.*new merge/);
data[7].merge_commit_sha=git('commit-tree',git('rev-parse',head+'^{tree}'),'-p',member,'-p',head,'-m','new merge');
flush();
await watch(0);
data[7].merge_commit_sha=merge;
data.mini.watch=false;
refused(/Mini tests failed.*new commit.*new merge/);
data.mini.history={[merge]:[{...previous,state:'error'}]};
assert.equal(invoke().status,0);
delete data.mini.history;
assert.match(invoke(1).stderr,/Mini tests failed/); assert.equal(sent().state,'failure');
job.completed_at='2020-12-28T19:13:59Z'; refused(/15 minutes/);
job.completed_at='2020-12-28T19:14:07Z';
assert.equal(invoke().status,0);
assert.notEqual(invoke(2).status,0); assert.equal(sent().state,'error');
const unreviewed=invoke(0,"sed 's/\"price\"/\"renamed\"/g' snapshot > changed && mv changed snapshot");
assert.notEqual(unreviewed.status,0);
assert.equal(sent().state,'error');
const moved=invoke(0,"sed 's/\"run_attempt\":2/\"run_attempt\":3/g' snapshot > moved && mv moved snapshot");
assert.notEqual(moved.status,0); assert.equal(sent().state,'error');

// A combined PR has no review record of its own. Its members do.
target=9;
Object.assign(data[8],{number:8,user:owner,head:{ref:'additional',sha:member,repo:source},base:data[7].base});
const tree=git('merge-tree','--write-tree',head,member);
const combined=git('commit-tree',tree,'-p',head,'-p',member,'-m','Compose #8');
const tested=git('commit-tree',tree,'-p',base,'-p',combined,'-m','merge');
git('push','-q','origin',combined+':refs/heads/land/example',tested+':refs/pull/9/merge');
const members='Integrates #7 at '+head+'\nIntegrates #8 at '+member;
data[9]={...data[7],number:9,head:{ref:'land/example',sha:combined,repo:source},
 merge_commit_sha:tested,body:members+'\n\n'+record.plane};
Object.assign(run,{head_sha:combined,head_branch:'land/example',pull_requests:[{number:9,base:{sha:base},head:{sha:combined}}]});
job.head_sha=combined; data.mini.aggregate[0].head_sha=combined;
refused(/no review/);
reviewed(8);
const batch=invoke();
assert.equal(batch.status,0,batch.stderr);
assert.equal(fs.readFileSync(file('ran'),'utf8').trim(),'test '+tested+' '+base);
data[9].body='Integrates #7 at '+head+'\n\n'+record.plane;
refused(/tree|combined/i);
data[9].body=members.replace(member,base)+'\n\n'+record.plane;
refused(/head|member/i);

""")

    def test_stop_observes_a_marker_already_written_before_watch(self):
        self.journey(r"""
const {promise,resolve}=Promise.withResolvers();
going=()=>{ fs.renameSync(file('cut'),file('held')); return promise; };
try {
 const observed=await Promise.race([stopAt('start','land'),new Promise(done=>setImmediate(()=>done(null)))]);
 assert.ok(observed,'a completed stop was missed');
} finally { resolve(); }
""")

    def test_owner_lock(self):
        self.journey(r"""
for (const patch of [{sha256:''},{lines:['1. Changed scope.']},{source:'other'}]) {
 fs.writeFileSync(saved,JSON.stringify({...record,...patch}));
 await reject('',/SHA-256/);
}
for (const [id,evidence] of [['server',{creationSource:'server'}],['at-answer',{time:'2026-12-19T00:03:00Z'}],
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
""", prove_intent=True)

    def test_a_yes_from_before_the_card_opened_counts(self):
        self.journey(r"""
// The stand-in opens each card at 00:01.
fs.rmSync(file('decision'),{force:true});
for (const [id,time] of [['at-open','2026-12-19T00:01:00Z'],['ten-minutes-before','2026-12-18T23:51:00Z']]) {
 decision(id,question(record),'approve','yes','',{time});
 fs.writeFileSync(saved,JSON.stringify({...record,card:id}));
 const got=await land(); assert.equal(got.outcome,'merged',JSON.stringify(got)); assert(!fs.existsSync(file('decision')),'nothing is asked again');
}
decision('no-words',question(record),'approve',null);
fs.writeFileSync(saved,JSON.stringify({...record,card:'no-words'}));
await reject('',/owner card/);
""")

    def test_main_can_relay_one_message_to_two_distinct_cards(self):
        self.journey(r"""
for (const [source,text] of [['mobile','all approved'],['web','[Assistant quote](t3-citation://thread/message?line=1&comment=all+approved)']]) {
 const ownerMessage='reply-'+source;
 const cards=[];
 for (const n of [1,2]) {
   fs.writeFileSync(file('intent.json'),JSON.stringify({...record,source:source+n,examples:['You approve both cards with one message.']}));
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

    def test_the_owners_voice_assistant_speaks_for_the_owner(self):
        self.journey(r"""
const signIn=path.join(scratchHome,'.config/agent-harness/owner-sign-in');
const own='made-up-sign-in', target=repo+'#7@'+head;
const spoken=(name,who=own)=>'message:mcp:client%3A'+who+':thread-send:'+name;
const outside={createdBy:'agent',creationSource:'mcp'};
const override={key:'land-override:'+target,decision:'Override review for '+target+'?',choices:['override','hold']};
const ask=(id,ownerMessage,extra={},request=question(record),choice='approve')=>{
 decision(id,request,choice,'approve','incident',{...outside,...extra,answer:{ownerMessage}});
 return ()=>readCard(id).answeredBy;
};
const change=ask('spoken',spoken('1')), early=ask('early',spoken('7'),{time:'2026-12-19T00:00:00Z'}), merge=ask('spoken-merge',spoken('2'),{text:'Merge anyway.'},override,'override');
const refused={
 'another sign-in':ask('other',spoken('3','another')), 'a longer id':ask('longer',spoken('4',own+'-2')),
 'the id in the text only':ask('text','message:mcp:thread-send:5',{text:spoken('5')}),
 'another thread':ask('elsewhere',spoken('6'),{thread:'other'}),
 'after the answer':ask('late',spoken('8'),{time:'2026-12-19T00:04:00Z'}), 'a blank message':ask('empty',spoken('9'),{text:' '}),
};
const none=()=>{ assert.equal(change(),''); assert.equal(merge(),''); assert.equal(readCard('card').answeredBy,'Main','a typed one still works'); };
none();
fs.mkdirSync(path.dirname(signIn),{recursive:true});
fs.writeFileSync(signIn,'\n'); none();
assert.equal(ask('no-id',spoken('10',''))(),'','an empty file names nobody');
fs.writeFileSync(signIn,own+'\n');
assert.equal(change(),'Main'); assert.equal(merge(),'Main'); assert.equal(early(),'Main','said before the card opened');
for (const [name,by] of Object.entries(refused)) assert.equal(by(),'',name);
fs.writeFileSync(file('intent.json'),JSON.stringify({...record,card:'spoken'}));
cli('verify-intent','intent.json');
assert.equal(log().at(-1).owner_message,spoken('1','hidden'));
assert(!fs.readFileSync(path.join(dir,'actions.jsonl'),'utf8').includes(own),'the merge log does not name the sign-in');
flush(); command(path.join(bin,'land'),'--override','spoken-merge');
const launch=JSON.parse(fs.readFileSync(file('launch')));
assert.equal((await land('',launch.prs,launch.override,{change:null})).outcome,'merged');
fs.rmSync(signIn); none();
""")

    def test_design_and_escalation(self):
        self.journey(r"""
fs.writeFileSync(saved,JSON.stringify({...record,design:''}));
await reject('',/design/);
for(const design of ['design: skipped','design: skipped one. two.'])assert.throws(()=>hashIntent({...record,design}));
assert.throws(()=>hashIntent({...record,plane:'wrong'}));
const reserved={...record,lines:['1. Buy a disk for $12.','2. Include the second file.'],approve:'Order the disk today.',exceptions:['spend'],card:'spend'};
reserved.sha256=hashIntent(reserved); decision('spend',question(reserved),'approve','approve');
fs.writeFileSync(path.join(dir,'intents',reserved.sha256+'.json'),JSON.stringify(reserved));
data[7].body=data[7].body.replace(record.sha256,reserved.sha256);
await reject('',/Await owner decision/);
const ask=JSON.parse(fs.readFileSync(file('decision')));
assert.match(ask.decision,/spend/); assert(ask.key.includes(head)); assert(!ask.decision.includes(head.slice(0,8)));
decision('reserved',ask,'approve','approve');
const approved=await land();
assert.equal(approved.outcome,'merged',JSON.stringify(approved));
assert(!calls().some(args=>args.includes('--admin')));
data[7].head.sha=member;
await reject('',/answered owner card/);
""")

    def test_parity_board_item_gate_in_land(self):
        self.journey(r"""
const parityRel = 'dot_local/share/agent-harness/hooks/parity_table.py';
const tableWithGap = item => [
  'ACCEPTED_CARD = "4c28954e"',
  'NO_JOBS = "Read-only jobs never start here."',
  'LACKS = {',
  item ? `    "claude": {"shartifact-vouch/Monitor": Gap(reason="tracked gap", item="${item}")},` : '    "claude": {},',
  '    "codex": {"caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD)},',
  '}',
  '',
].join('\n');
const closedHead = commit('parity-closed', base, {[parityRel]: tableWithGap('AGENT-9001')});
const missingHead = commit('parity-missing', base, {[parityRel]: tableWithGap('AGENT-9002')});
const unknownHead = commit('parity-unknown', base, {[parityRel]: tableWithGap('AGENT-9003')});
const openHead = commit('parity-open', base, {[parityRel]: tableWithGap('AGENT-9004')});
data.plane_items = {
  'AGENT-9001': {group: 'completed'},
  'AGENT-9002': {exit: 3},
  'AGENT-9003': {exit: 1},
  'AGENT-9004': {group: 'started'},
};
for (const sha of [closedHead, missingHead, unknownHead]) {
  data[7].head.sha = sha;
  await reject('', /Parity board-item check failed for #7/);
}
// An un-rebased PR branched before main removed a closed gap must still merge when combined.head is clean.
const oldMain = commit('old-main-with-closed-gap', base, {[parityRel]: tableWithGap('AGENT-9001')});
const unrelatedPr = commit('unrelated-pr-from-old-main', oldMain, {'unrelated.txt': 'ok\n'});
const cleanMain = commit('clean-main-without-gap', oldMain, {[parityRel]: tableWithGap(null)});
data.base = cleanMain;
data[7].head.sha = unrelatedPr;
const rebasedOk = await land();
assert.equal(rebasedOk.outcome, 'merged', JSON.stringify(rebasedOk));
// Reset base and verify an open board item on the composed head merges.
data.base = base;
data[7].head.sha = openHead;
const ok = await land();
assert.equal(ok.outcome, 'merged', JSON.stringify(ok));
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
assert(calls().some(args=>args[1]?.endsWith('protection/required_status_checks')));
assert(!calls().some(args=>args.includes('--admin')));
""",repo='cartwmic/scratch')

    def test_receipts_follow_the_review_lead_but_serious_findings_stay_immediate(self):
        self.journey(r"""
fs.mkdirSync(path.join(tmpState,'agent-ops'),{recursive:true});
fs.writeFileSync(path.join(tmpState,'agent-ops','notice-minutes'),'20');
same((await land()).sends.map(s=>s.thread),['coord-thread']);
openThread('my-lead');
event('review',{id:'review-run',request:{notifyThreadId:'my-lead'}});
same((await land()).sends.map(s=>s.thread),['my-lead']);
openThread('other-lead');
event('review',{id:'second-run',request:{notifyThreadId:'other-lead'}});
const batch=await land('',[7,8],'',{change:r=>r.pr===7?r:{...r,rounds:r.rounds.map(x=>({...x,run:'second-run'}))}});
same(batch.sends.map(s=>s.thread).sort(),['my-lead','other-lead']);
for(const m of batch.sends) assert.equal(m.body.match(/pull\//g).length,1);
same((await land('',[7],'',{change:withFinding({serious:true,already:true})})).sends.map(s=>s.thread),['my-lead']);
for (const [id, extra] of [
  ['closed-lead', {payload:JSON.stringify({settledAt:'2026-12-26T00:00:00Z'})}],
  ['archived-lead', {archivedAt:'2026-12-26T00:00:00Z'}],
  ['deleted-lead', {deletedAt:'2026-12-26T00:00:00Z'}],
]) {
  event('review',{id:id+'-run',request:{notifyThreadId:id}});
  openThread(id, extra);
  same((await land('',[7],'',{notifyThreadId:'my-lead',change:r=>withFinding({serious:true,already:true})({...r,rounds:r.rounds.map(x=>({...x,run:id+'-run'}))})})).sends.map(s=>s.thread),['coord-thread']);
}
""")

    def test_catch_up_holds_receipts_and_warns_both_responsible_threads(self):
        self.journey(r"""
const ops=path.join(tmpState,'agent-ops');
fs.mkdirSync(ops,{recursive:true});
fs.writeFileSync(path.join(ops,'notice-minutes'),'catch-up');
openThread('my-lead');
openThread('lead-thread');
event('review',{id:'review-run',request:{notifyThreadId:'my-lead'}});
const savedNews=()=>JSON.parse(fs.readFileSync(path.join(ops,'waiting-main.json')));
const routine=await land('',[7],'',{change:marked('declined',{},{serious:true})});
assert.match(savedNews()[0].text,/It loses a space\. \(It is meant to\.\)/);
same(routine.sends,[]);
const coordNews=()=>JSON.parse(fs.readFileSync(path.join(ops,'waiting-coordinator.json')));
assert.match(coordNews()[0].text,/It loses a space/);
assert.match(savedNews()[0].text,/Merged Price .*pull\/7/);
const beforeLead=coordNews().length;
const warning=await land('',[7],'',{notifyThreadId:'lead-thread',change:withFinding({serious:true,already:true})});
same(warning.sends.map(s=>s.thread),['my-lead']);
assert.match(warning.sends[0].body,/It loses a space/);
assert(warning.sends[0].body.endsWith('\nJob: AGENT-467\nSeat: as my-lead'),'the turn it wakes is work on the item of the change');
same(coordNews().length,beforeLead);
assert.equal(savedNews().length,2);
const small=await land('',[7],'',{change:withFinding({breaks:'Small but unresolved.'})});
same(small.sends.map(s=>s.thread),['my-lead']);
assert.match(small.sends[0].body,/Findings nobody marked:[^]*Small but unresolved/);
same(coordNews().length,beforeLead);
event('review',{id:'closed-review',request:{notifyThreadId:'settled-lead'}});
openThread('settled-lead',{payload:JSON.stringify({settledAt:'2026-12-26T00:00:00Z'})});
const closedSerious=await land('',[7],'',{notifyThreadId:'lead-thread',change:r=>withFinding({serious:true,already:true})({...r,rounds:r.rounds.map(x=>({...x,run:'closed-review'}))})});
same(closedSerious.sends.map(s=>s.thread),['coord-thread']);
assert.match(closedSerious.sends[0].body,/It loses a space/);
assert.match(closedSerious.sends[0].full,/\nJob: AGENT-467\nSeat: as coord-thread$/);
const earlier=r=>{
 const old=withFinding({serious:true,already:true})({...r,rounds:[{...r.rounds[0],head:base,run:'closed-review'}]});
 return reviewers().reduce((record,seat)=>R.addReview(record,2,answerOf(seat),[]),R.newRound(old,{...r.rounds[0],run:'closed-review'}));
};
const stale=await land('',[7],'',{change:earlier});
same(stale.sends,[]);
assert.match(coordNews().at(-1).text,/Faults from before this change[^]*It loses a space/);
const closedSmall=await land('',[7],'',{change:r=>withFinding({breaks:'Small for closed lead.'})({...r,rounds:r.rounds.map(x=>({...x,run:'closed-review'}))})});
same(closedSmall.sends,[]);
assert.match(coordNews().at(-1).text,/Findings nobody marked:[^]*Small for closed lead/);
const later=await land('',[7],'',{change:marked('follow-up')});
same(later.sends,[]);
assert.match(coordNews().at(-1).text,/Findings for a follow-up:[^]*It loses a space/);
""")

    def test_unprotected_personal(self):
        self.journey(r"""
assert(!JSON.parse(fs.readFileSync(saved)).card);
const success=await land('unprotected');
assert.equal(success.outcome,'merged',JSON.stringify(success));
assert(calls().some(a=>a[1]?.includes(head+'/statuses?')));
await reject('unprotected-red',/Failed check/);
await reject('unprotected-status',/Failed commit status/);
await reject('forbidden',/gh api failed/);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
await reject('protection-changed',/Main protection changed/);
""", repo='cartwmic/scratch', prove_intent=True)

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
assert.equal(polls.filter(i=>i<published).length,4,JSON.stringify(events));
assert(polls.at(-1)>published && polls.at(-1)<events.findIndex(a=>a[1]==='merge'));
process.env.MERGE_GATE_WAIT_MS='1';
declareNoCI();
for (const [fault,reason] of [['unprotected-active',/Timed out waiting for integration CI/],
                              ['unprotected-404',/gh api failed/],
                              ['unprotected-incomplete',/Incomplete GitHub Actions workflow list/]]) {
 await reject(fault,reason,[7,8]);
 assert(!calls().some(a=>a.includes('context=land/reviewed')));
}
""",repo='cartwmic/scratch')

    def test_unlisted_integration_waits_for_external_checks(self):
        self.journey(r"""
copy(path.join(repoRoot,'dot_local/bin/executable_ci-main-status'),path.join(bin,'ci-main-status'));
data.base=commit('new-main',base,{'unrelated':'new file'});
process.env.MERGE_GATE_POLL_MS='1';
await reject('unprotected-third-failure',/Failed commit status external/,[7]);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
process.env.MERGE_GATE_WAIT_MS='1';
await reject('unprotected-empty',/Timed out waiting for integration CI/,[7,8]);
assert(!calls().some(a=>a.includes('context=land/reviewed')));
""",repo='cartwmic/scratch')

    def test_listed_repository_requires_explicit_no_ci(self):
        self.journey(r"""
data.base=commit('new-main',base,{'unrelated':'new file'});
process.env.MERGE_GATE_POLL_MS='1';
for (const field of ["", ", 'no_ci': False", ", 'no_ci': 'false'"]) {
 fs.writeFileSync(path.join(bin,'ci-main-status'),
  "def repos(): return {'sample': {'github': '"+repo+"'"+field+"}, 'other': {'github': 'other/repo', 'no_ci': True}}\n");
 data.polls=0;
 await reject('unprotected-third-failure',/Failed commit status external/,[7]);
 assert.equal(JSON.parse(fs.readFileSync(file('snapshot'))).polls,3);
 assert(!calls().some(a=>a.includes('context=land/reviewed')));
}
""",repo='cartwmic/scratch')

    def test_premerge_requires_late_source_status_on_the_combined_commit(self):
        self.journey(r"""
declareNoCI();
await reject('unprotected-late-source',/Not finished yet: commit status source-only/,[7,8]);
const events=calls();
const published=events.findIndex(a=>a.includes('context=land/reviewed'));
assert(published>=0);
assert(events.slice(0,published).some(a=>a[1]?.includes(member+'/statuses?')));
assert(events.slice(published+1).some(a=>a[1]?.includes(member+'/statuses?')));
""",repo='cartwmic/scratch')

    def test_integration_only_status_arriving_during_premerge(self):
        self.journey(r"""
declareNoCI();
for (const [fault,reason] of [['unprotected-late-failure',/Failed commit status external/],
                              ['unprotected-late-pending',/Not finished yet: commit status external/]]) {
 await reject(fault,reason,[7,8]);
 assert(calls().some(a=>a.includes('context=land/reviewed')));
}
""",repo='cartwmic/scratch')

    def test_unprotected_integration_without_active_workflows(self):
        self.journey(r"""
declareNoCI();
data.base=commit('advanced-main',base,{'unrelated':'new file'});
for (const [fault,prs] of [['unprotected-none',[7]],['unprotected-empty',[7,8]]]) {
 const result=await land(fault,prs);
 assert.equal(result.outcome,'merged',JSON.stringify(result));
 const target=result.trace.find(r=>r.outcome==='tested').head;
 assert(![head,member].includes(target));
 const events=calls();
 const published=events.findIndex(a=>a.includes('context=land/reviewed'));
 const merged=events.findIndex(a=>a[1]==='merge');
 assert(published>0 && merged>published);
 for (const phase of [events.slice(0,published),events.slice(published+1,merged)]) {
  for (const route of [target+'/check-runs',target+'/statuses?','/actions/workflows']) {
   assert.equal(phase.filter(a=>a[1]?.includes(route)).length,1,fault+' '+route);
  }
 }
}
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
const beforeMerge=events.slice(firstCI,events.findIndex(a=>a[1]==='merge'));
for (const route of ['commits/main','pulls/7','pulls/8','pulls/9']) {
 assert(beforeMerge.some(a=>a[1]?.endsWith('/'+route)),route);
}
""")

    def test_retained_merge_checks(self):
        self.journey(r"""
data[7].title='Do not publish 192.168.10.22';
await reject('',/public-text-check/);
data[7].title='Price';
await reject('plane',/Plane check failed/);
const originalBody=data[7].body;
data[7].body=originalBody.replace(record.plane,'');
await reject('',/one Plane line\. pr-open --edit adds it from the request/);
data[7].body=originalBody;
await reject('red',/^Main is red: /,[7,8]);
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
flush(); fs.copyFileSync(file('snapshot'),path.join(checkout,'snapshot'));
execFileSync(path.join(bin,'land'),['7'],{cwd:checkout});
const launch=JSON.parse(fs.readFileSync(path.join(checkout,'launch')));
assert.equal(launch.project,'p');
assert.equal(launch.projectPath,checkout);
const {evidence}=globals.__loadHarnessFile('workflow_clients/land-io.ts').landIo({repo,projectPath});
assert.equal(await evidence('project',checkout),'p');
sql("DROP VIEW projection_projects; CREATE VIEW projection_projects AS SELECT 'next' project_id, '"+alias+"' workspace_root, NULL deleted_at");
assert.equal(await evidence('project',checkout),'next');
sql("DROP VIEW projection_projects");
await assert.rejects(evidence('project',checkout),/python3 -IB failed/);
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
// The PR was closed and reopened, so its head was tested twice. For plain `land` the newer result counts, and `land 7` refuses it.
data.again={[head]:{1:'failure'}}; await reject('',/Ambiguous/); assert.equal((await land('',[7],'',{ready:true})).outcome,'merged');
data.again={[head]:{999:'failure'}}; await reject('',/Require successful GitHub Actions ci-ok/,[7],'',{ready:true});
delete data.again;
assert(!calls().some(a=>a.includes('context=land/reviewed')));
await reject('status-failed',/gh api failed/);
""")

    def test_comments(self):
        self.journey(r"""
const owner=repo.split('/')[0];
const comment=(id,login,body='please read')=>({id,body,user:{login}});
data.comments=[comment(1,'someone'),comment(2,'helper[bot]'),comment(3,owner,'> [!NOTE]\n> 🤖 Agent-assisted reply for @'+owner+'\n\nnoted')];
data.threads=['someone','helper[bot]'];
assert.equal((await land()).outcome,'merged','only the owner can hold a merge');
// A review shows the owner's comments and starts all the same.
const start=()=>{ flush(); fs.rmSync(file('launch'),{force:true}); const said=command(kit,'review','7'); assert.equal(JSON.parse(fs.readFileSync(file('launch'))).pr,7); return said; };
assert.match(start(),/^Started\./);
data.comments.push(comment(4,owner));
assert.match(start(),/1 unread comment\(s\)[^]*issue:4 [^]*please read[^]*land waits[^]*comment-sync ack --pr [^]*Started\./);
data.fault='threads-unreadable'; assert.match(start(),/^The review starts all the same[^]*Started\./); data.fault='';
assert.equal((await reject('',/owner's comments.*comment-sync ack/)).trace.find(r=>r.stage==='result').failed_stage,'load');
assert.equal((await reject('late',/owner's comments/)).trace.find(r=>r.stage==='result').failed_stage,'merge');
data.comments.pop();
await reject('threads-unreadable',/owner's comments are open or could not be read/);
// The owner can also start a thread on the PR land opens for the combined commit.
data.integrationThreads=[owner];
const combined=await reject('',/owner's comments.*#9 .*Resolve any thread/,[7,8]);
assert.equal(combined.trace.find(r=>r.stage==='result').failed_stage,'merge');
data.threads.push(owner);
await reject('',/owner's comments.*#7 .*Resolve any thread/);
""")

    def test_combined_tree(self):
        self.journey(r"""
await reject('red',/^Main is red: /,[7,8]);
await reject('race',/Fix-forward/);
const fixCard=JSON.parse(fs.readFileSync(file('decision')));
assert.match(fixCard.readerText,/Price[\s\S]*differs from the tested version[\s\S]*\*\*Repair the unexpected merge in dotfiles now\?\*\*[\s\S]*Full record/);
checkQuestion('Price','differs from the tested version');
const snap7=JSON.parse(fs.readFileSync(file('snapshot')))[7];
assert.equal(fixCard.key,'land-fix-'+snap7.merge_commit_sha);
assert.match(fixCard.background,/^\d{4}-\d\d-\d\d .*merge check.*not verified/);
assert.equal(fixCard.decision,'Fix forward '+repo+'? The merged commit did not match what was tested.');
data[8].title='Search the catalog';
await reject('race',/Fix-forward/,[8]);
const other=JSON.parse(fs.readFileSync(file('decision')));
assert.match(other.readerText,/Search the catalog/);
assert(!other.readerText.includes('Price'));
const failed=await reject('race',/Fix forward/,[7,8]);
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

    def test_plain_land_takes_what_is_ready_and_says_why_it_leaves_the_rest(self):
        self.journey(self.PLAIN + r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const request=(source,extra)=>{ const other={...record,source,...extra}; other.sha256=hashIntent(other); fs.writeFileSync(path.join(dir,'intents',other.sha256+'.json'),JSON.stringify(other)); return other; };
const cite=(pr,other)=>{ data[pr].body=data[pr].body.replace(record.sha256,other.sha256); reviewed(pr); };
reviewed(7); reviewed(8);
add(10);
add(11).draft=true; reviewed(11);
add(12); cite(12,request('owner-2',{card:'not-answered'}));
add(13,{'price.py':'another price\n'}); reviewed(13);
add(14); reviewed(14);
add(15); reviewed(15);
add(16).base.ref='next'; reviewed(16);
add(17); reviewed(17);
add(18); reviewed(18); addEntry(repo,18,()=>({type:'lock',run:'busy'})); t3Runs({busy:{status:'running'}});
const spend=request('owner-3',{exceptions:['spend'],card:'spend'}); decision('spend',question(spend),'approve','yes');
add(19); cite(19,spend);
add(20); reviewed(20,doubted([first,'declined'],[second,'declined']));
add(21).head.repo=null; reviewed(21);
// The PR of another landing's combined commit, as land writes it.
Object.assign(add(22),{body:'Integrates #7 at '+head+'\n\n'+record.plane}).head.ref='land/run';
data.checks={[data[14].head.sha]:'failure',[data[15].head.sha]:'pending'}; data.again={[head]:{1:'failure'}};
Object.assign(data,{commentsOn:17,comments:[{id:4,body:'please wait',user:{login:'cartwmic'}}]});
const want={7:'Price',8:'Price',
 10:/The review is not complete\. #10: there is no review\./,
 11:/It is a draft\./,
 12:/Await owner decision not-answered, /,
 13:/It clashes with main or with a change taken before it\./,
 14:/Require successful GitHub Actions ci-ok/,
 15:/Not finished yet: ci-ok/,
 16:/Expected an open same-repo PR to main/,
 17:/The owner's comments are open/,
 18:/Run busy has #18\./,
 19:/#19: Await owner decision: only `land 19` asks for it\./,
 20:/#20: reviewers said it does not fit what the owner approved\. Await owner decision: only `land 20` asks for it\./,
 21:/Expected an open same-repo PR to main/,
 22:/Use change brief and include one Intent line/};
const check=lines=>{
 same(lines.filter(line=>/^(Ready|Left out):/.test(line)).map(line=>Number(/#(\d+)/.exec(line)[1])),Object.keys(want).map(Number));
 for(const [pr,why] of Object.entries(want)) assert(lines.some(line=>typeof why==='string'?line==='Ready: #'+pr+' '+why:line.startsWith('Left out: #'+pr+': ')&&why.test(line)),pr+': '+lines.join('\n'));
 assert(!fs.existsSync(file('decision')),'the owner is asked nothing');
};
const wrote=()=>calls().filter(args=>args[0]==='pr'||args[1]?.includes('/statuses/')||args.includes('start'));
check(plain('--look')); assert.equal(started(),null,'a look starts nothing'); same(wrote(),[]);
const looked=log().at(-1); same([looked.action,looked.outcome,looked.look,looked.ready,looked.left.length],['change-land','looked',true,['7','8'],13]);
const lines=plain(); check(lines); assert(lines.some(line=>line.startsWith('Started.')));
const {prs,heads:pinned,ready}=started(); same([prs,pinned,ready],[[7,8],[head,member],true]);
assert(!calls().some(args=>['create','merge'].includes(args[1])));
const out=await run(); assert.equal(out.outcome,'merged',JSON.stringify(out));
same(out.trace.at(-1).prs,[7,8]); assert(!fs.existsSync(file('decision')));
// The owner answered both questions. Now nobody has to ask.
decision('reserved',{key:'land-intent-reserved-'+spend.sha256+'-19-'+data[19].head.sha,decision:'Approve spend for '+repo+'#19@'+data[19].head.sha+' under intent '+spend.sha256+'?',choices:['approve','reject']},'approve','yes');
decision('fits',R.fitsQuestion(readRecord(repo,20)),'approve','yes');
assert(plain('--look').includes('Ready: #19 Price')); assert(plain('--look').includes('Ready: #20 Price')); assert(!fs.existsSync(file('decision')));
// Nothing is ready. Without 7, the clash of 13 was gone too.
for(const pr of [7,8,13,19,20]) data[pr].draft=true;
assert.equal(plain().at(-1),'Nothing is ready to merge.'); assert.equal(started(),null); same([log().at(-1).outcome,log().at(-1).look],['looked',false]);
// The old form, and other mistakes.
for(const args of [['--batch','7','8'],['7','8'],['--look','7'],['--override'],['x'],['']]) assert.throws(()=>plain(...args),/Use land to merge every change that is ready/);
""")

    BATCH_MERGE = r"""
const f=pr=>'file-'+pr;
let all=[7,8,10];
delete data[8]; add(8); add(10);
const files=()=>git('ls-tree','--name-only',JSON.parse(fs.readFileSync(file('snapshot')))[9].merge_commit_sha).split('\n');
const merges=async(prs,out,why)=>{
 for(const pr of all) reviewed(pr);
 plain(); same(started().prs,all);
 const got=await run(); assert.equal(got.outcome,'merged',JSON.stringify(got));
 same(got.trace.filter(r=>r.step==='left-out').map(r=>r.pr),out);
 same(got.trace.at(-1).prs,prs); same(prs.map(pr=>files().includes(pr===7?'other':f(pr))),prs.map(()=>true));
 for(const pr of out){ assert(!files().includes(f(pr))); assert(got.summary.includes('#'+pr+': '+why),got.summary); assert(got.sends[0].body.includes('Left out: ')); assert(got.sends[0].body.includes('#'+pr+': '+why)); }
 same(got.trace.filter(r=>r.outcome==='sending').length,1); assert.equal(calls().filter(a=>a[1]==='merge').length,1);
 assert.equal(git('ls-remote','origin','refs/heads/land/*'),''); assert(!fs.existsSync(file('decision')));
};
const red='The tests fail when it is added to the others. Require successful GitHub Actions ci-ok';
"""

    def test_a_change_that_breaks_a_batch_comes_out_and_the_rest_merge(self):
        self.journey(self.PLAIN + self.BATCH_MERGE + r"""
// Three are ready and only the second breaks the tests.
data.breaks=[f(8)]; await merges([7,10],[8],red);
""")

    def test_a_cancelled_job_does_not_hide_a_real_batch_failure(self):
        self.journey(self.PLAIN + self.BATCH_MERGE + r"""
// GitHub cancelling another job hides no real failure.
data.breaks=[f(8)]; data.jobs={linux:'failure',mac:'cancelled'}; await merges([7,10],[8],red);
""")

    def test_a_third_change_breaking_a_four_pr_batch_comes_out_alone(self):
        self.journey(self.PLAIN + self.BATCH_MERGE + r"""
all=[7,8,10,11]; add(11);
data.breaks=[f(10)]; await merges([7,8,11],[10],red);
""")

    def test_two_changes_breaking_a_four_pr_batch_both_come_out(self):
        self.journey(self.PLAIN + self.BATCH_MERGE + r"""
all=[7,8,10,11]; add(11);
data.breaks=[f(8),f(11)]; await merges([7,10],[8,11],red);
""")

    def test_a_clean_four_pr_batch_merges_together(self):
        self.journey(self.PLAIN + self.BATCH_MERGE + r"""
all=[7,8,10,11]; add(11);
await merges(all,[],'');
""")

    def test_cancelled_only_batch_failure_blames_nobody(self):
        self.journey(self.PLAIN + r"""
const f=pr=>'file-'+pr;
const all=[7,8,10,11];
delete data[8]; add(8); add(10); add(11);
// GitHub only cancelled a job, and nothing failed. That blames nobody.
Object.assign(data,{breaks:[f(8)],jobs:{linux:'success',mac:'cancelled'}}); for(const pr of all) reviewed(pr);
plain(); const cancelled=await run(); assert.equal(cancelled.outcome,'refused'); assert.match(cancelled.summary,/^Require successful/);
assert(!cancelled.trace.some(r=>r.step==='left-out')); same(cancelled.trace.at(-2).prs??all,all);
""")

    def test_late_changes_after_look_leave_out_affected_prs_and_race_refuses(self):
        self.journey(self.PLAIN + r"""
const f=pr=>'file-'+pr;
const all=[7,8,10,11];
delete data[8]; add(8); add(10); add(11);
// After the look: the owner writes on one PR, another gets a new commit, a third is closed.
const late=async change=>{ for(const pr of all) reviewed(pr); plain(); const {prs,heads,ready}=started(); const before={...data}; change(); const got=await land('',prs,'',{change:null,heads,ready}); data=before; return got; };
const three=await late(()=>{ Object.assign(data,{commentsOn:8,comments:[{id:4,body:'please wait',user:{login:'cartwmic'}}]}); data[10]={...data[10],state:'closed'}; data[11]=pin(commit('newer',data[11].head.sha,{'newer':'x\n'})); });
assert.equal(three.outcome,'merged',JSON.stringify(three)); same(three.trace.at(-1).prs,[7]); same(three.trace.filter(r=>r.step==='left-out').map(r=>r.pr).toSorted(),[10,11,8].toSorted());
// One comes out for a comment and the last one fails the tests. The message names both.
data.moved=commit('main-moved',base,{'unrelated':'x\n'});
const both=await late(()=>{ for(const pr of [10,11]) data[pr]={...data[pr],state:'closed'}; Object.assign(data,{base:data.moved,breaks:[f(8)],commentsOn:7,comments:[{id:4,body:'please wait',user:{login:'cartwmic'}}]}); });
assert.equal(both.outcome,'refused'); assert.match(both.summary,/^Nothing is left to merge\. Left out: #7: The owner's comments are open[^]*#8: Require successful GitHub Actions ci-ok/);
// None is left.
const none=await late(()=>{ for(const pr of all) data[pr]={...data[pr],state:'closed'}; });
assert.equal(none.outcome,'refused'); assert.match(none.summary,/^Nothing is left to merge\. Left out: #7: [^]*#8: [^]*#10: [^]*#11: /); same(none.trace.find(r=>r.stage==='result').prs,all);
// A merge that GitHub shows with another parent opens no card either. The refusal says what to look at.
for(const pr of all) reviewed(pr);
const odd=await land('race',all,'',{change:null}); assert.equal(odd.outcome,'refused'); assert.match(odd.summary,/^Merge readback mismatch\. Fix forward /); assert(!fs.existsSync(file('decision')));
""")

    def test_when_main_is_red_no_change_is_blamed(self):
        self.journey(self.PLAIN + r"""
const made=()=>calls().filter(args=>args[1]==='create').map(args=>args[args.indexOf('--title')+1]);
delete data[8]; add(8); add(10);
const all=[7,8,10], start=async()=>{ for(const pr of all) if(data[pr].state==='open') reviewed(pr); plain(); return run(); };
const stopped=out=>{
 assert.equal(out.outcome,'refused',JSON.stringify(out));
 assert.equal(out.summary,'Main is red: its tests fail without any of these changes too. Nothing was merged and no change is to blame. Repair main first');
 assert(!out.trace.some(r=>r.step==='left-out')); assert.equal(out.trace.filter(r=>r.stage==='result').length,1);
 assert.equal(git('ls-remote','origin','refs/heads/land/*'),''); assert(!fs.existsSync(file('decision')));
};
// A file that is on main already fails the tests.
data.base=commit('red-main',base,{broken:'x\n'}); data.breaks=['broken'];
stopped(await start()); same(made(),['Land #7, #8, #10','Test main alone']);
// All three stay ready: the look finds them with the reviews they had.
const looked=command(path.join(bin,'land'),'--look'); for(const pr of all) assert(looked.includes('Ready: #'+pr+' '),looked);
for(const pr of [8,10]) data[pr].state='closed';
stopped(await start()); same(made(),['Land #7','Test main alone']);
// Somebody repairs main while the tests of the batch run. That blames nobody either: the next run tests on the new main.
const repair=name=>{ git('switch','-q','-c',name,data.base); git('rm','-q','broken'); git('commit','-qm',name); git('push','-q','origin',name); return git('rev-parse','HEAD'); };
data.repaired=repair('repaired-main');
const met=await start(); assert.equal(met.outcome,'refused',JSON.stringify(met)); assert.match(met.summary,/^main moved\. Restart land/); assert(!met.trace.some(r=>r.step==='left-out'));
same(made(),['Land #7']); delete data.repaired;
// The change that repairs main merges, and the others with it.
for(const pr of [8,10]) data[pr].state='open';
data[10]=pin(repair('repair'));
const repaired=await start(); assert.equal(repaired.outcome,'merged',JSON.stringify(repaired)); same(repaired.trace.at(-1).prs,all);
// Main is green: it is tested once, and each change that breaks comes out, as before.
for(const pr of all) Object.assign(data[pr],{state:'open',merged:false}); data.base=base; add(11); data[10]=data[11]; delete data[11];
data.breaks=['file-8','file-11'];
const found=await start(); assert.equal(found.outcome,'merged',JSON.stringify(found)); same(found.trace.at(-1).prs,[7]);
same(found.trace.filter(r=>r.step==='left-out').map(r=>r.pr),[8,10]); assert.equal(made().filter(title=>title==='Test main alone').length,1);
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
fs.rmSync(path.join(dir,'reviews'),{recursive:true,force:true});
const result=await land('',launch.prs,launch.override,{change:null});
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert.match(result.sends[0].body,/pull\/7 without a review, by the owner's override\.$/);
const row=result.trace.at(-1);
assert.equal(row.action,'owner-override'); assert.equal(row.outcome,'approved'); assert.equal(row.reason,'incident');
assert.match(row.merge_sha,/^[a-f0-9]{40}$/);
assert(calls().some(args=>args[1]==='merge'&&args[2]==='7'&&args.includes('--admin')&&args.includes(head)));
assert(!calls().some(args=>args[1]?.includes('statuses/')));
assert(!result.trace.some(row=>row.step==='publish-status'));
const risky=await land('',[7],'right',{change:marked('declined',{},{serious:true})});
assert.equal(risky.trace.filter(row=>row.action==='serious-declined').length,1,'an override merge logs what the lead declined');
assert.match(risky.sends[0].body,/pull\/7, by the owner's override\.\nFindings left as they are:\n#7 \(serious\): It loses a space\. \(It is meant to\.\)$/);
const unmarked=await land('',[7],'right',{change:withFinding({serious:true})});
same(unmarked.sends.map(s=>s.thread),['coord-thread',mainThread]);
assert.match(unmarked.sends[1].body,/pull\/7, by the owner's override\.\nFindings nobody marked:\n#7 \(serious\): It loses a space\.$/);
assert.match((await land('',[7],'right',{change:marked('follow-up')})).sends[0].body,/override\.\nFindings for a follow-up:\n#7: It loses/);
assert.match((await land('',[7],'right',{change:withFinding()})).sends[0].body,/override\.\nFindings nobody marked:\n#7: It loses a space\.$/);
data.moved=commit('new-main',base,{'unrelated':'other'});
await reject('move',/Override requires/,[7],'right');
assert(!calls().some(a=>a[1]==='create'));
data.base=data.moved;
await reject('',/Override requires/,[7],'right');
assert(!calls().some(a=>a[1]==='create'));
await reject('',/exact repository/,[7,8],'right');
assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
""")

    def test_only_a_later_no_from_the_owner_beats_an_override(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const id='1-'+first.name+'-1', got={}, want={}, before='2026-12-19T00:02:30Z', after='2026-12-19T00:04:00Z', later='2026-12-19T00:05:00Z';
// The override is answered at 00:03.
const override=sha=>{
 const target=repo+'#7@'+sha, card='override-'+sha.slice(0,7);
 decision(card,{key:'land-override:'+target,decision:'Override review for '+target+'?',choices:['override','hold']},'override','please override','incident');
 return card;
};
const forget=()=>sql("DELETE FROM transcript WHERE event->>'$.id' LIKE 'card-%'");
const answer=(card,ask,choice,answeredAt)=>decision('card-'+card,ask,choice,choice,'',{answer:{answeredAt}});
const tried=async(name,expected,sha=data[7].head.sha)=>{
 fs.rmSync(file('decision'),{force:true});
 const {outcome,summary}=await land('',[7],override(sha),{change:null});
 got[name]=outcome==='merged'?outcome:summary; want[name]=expected;
 assert(!fs.existsSync(file('decision')),name+': an override opens no card');
};
const stops=why=>'The override does not answer this. #7: '+why+'An answered owner card for this exact request is required. See change settle <pr>, or run change review <pr>.';
const risk=(extra={},kind='follow-up')=>{ reviewed(7,marked(kind,{card:'card-risk',...extra},{serious:true})); return R.markQuestion(readRecord(repo,7),id,mark(kind,extra)); };
const unfit=()=>{ reviewed(7,doubted([first,'declined'],[second,'declined'])); return R.fitsQuestion(readRecord(repo,7)); };
const fitWhy='reviewers said it does not fit what the owner approved. ';
for(const [kind,ask,why] of [['risk',risk,id+': '],['unfit',unfit,fitWhy]]){
 for(const [name,choice,at,expected] of [['no, later','reject',after,stops(why)],['no, at the same time','reject','2026-12-19T00:03:00Z',stops(why)],['no, without a time','reject',null,stops(why)],
  ['no, earlier','reject',before,'merged'],['yes, later','approve',after,'merged'],['no answer',null,null,'merged']]){
  forget(); const asked=ask(); if(choice) answer('risk',asked,choice,at);
  await tried(kind+': '+name,expected);
 }
}
// The owner said no, and then the lead asked again or declined it. A new yes from the owner does undo it.
for(const [name,extra,yes,expected] of [['asked again',{card:'card-again'},false,stops(id+': ')],['declined instead',{card:''},false,stops(id+': ')],['asked again, yes',{card:'card-again'},true,'merged']]){
 forget(); answer('risk',risk(),'reject',after);
 const again=risk({at:'2026-12-22T01:00:00Z',...extra},extra.card?'follow-up':'declined'); if(yes) answer('again',again,'approve',later);
 await tried(name,expected);
}
// Nor does another doubt undo the no about the doubts before it. Fixing them all does.
forget(); answer('unfit',unfit(),'reject',after);
addEntry(repo,7,now=>({type:'round',...now.rounds[0]}));
addEntry(repo,7,()=>({type:'answer',round:2,reviewer:answerOf(second,{fits:false,fitsReason:'It adds a page.'}),findings:[]}));
await tried('no, then another doubt',stops(fitWhy));
for(const about of [doubt(first),doubt(second),'2-'+second.name+'-fits']) addEntry(repo,7,()=>({type:'mark',id:about,mark:mark('fixed')}));
await tried('no, then every doubt fixed','merged');
forget(); reviewed(7,doubted([first,'declined'])); answer('unfit',R.fitsQuestion(readRecord(repo,7),true),'reject',after);
await tried('later no to the doubt of one reviewer',stops(fitWhy));
// A no without a time may be the newest answer.
forget(); answer('risk',risk(),'reject',null); answer('again',risk({at:'2026-12-22T01:00:00Z',card:'card-again'}),'approve',later);
await tried('no without a time, then yes',stops(id+': '));
// A later yes that nobody can prove is not a no, unless it tries to undo an earlier no;
// a verified yes between an earlier no and a later unproven yes still stands.
forget(); decision('card-risk',risk(),'approve',null,'',{answer:{answeredAt:after,answeredBy:'client',answeredBySession:'gone',ownerMessage:undefined}});
await tried('yes, not proven','merged');
forget(); answer('risk',risk(),'reject',after);
decision('card-again',risk({at:'2026-12-22T01:00:00Z',card:'card-again'}),'approve',null,'',{answer:{answeredAt:later,answeredBy:'client',answeredBySession:'gone',ownerMessage:undefined}});
await tried('no, then unproven yes',stops(id+': '));
forget(); answer('risk',risk(),'reject',after);
answer('verified',risk({at:'2026-12-22T01:00:00Z',card:'card-verified'}),'approve',later);
decision('card-unproven-last',risk({at:'2026-12-22T02:00:00Z',card:'card-unproven-last'}),'approve',null,'',{answer:{answeredAt:'2026-12-19T00:06:00Z',answeredBy:'client',answeredBySession:'gone',ownerMessage:undefined}});
await tried('no, then verified yes, then unproven yes','merged');
// Across finding IDs (repeated fault): an unproven yes on the new ID cannot undo an earlier no on the old ID.
forget(); answer('risk',risk(),'reject',after);
addEntry(repo,7,()=>({type:'mark',id,mark:mark('fixed')}));
addEntry(repo,7,now=>({type:'round',...now.rounds[0]}));
addEntry(repo,7,()=>({type:'answer',round:2,reviewer:answerOf(first),findings:[{key:id,where:'price.py:1',breaks:'It loses a space.',happens:'When printed.',serious:true,already:false}]}));
const id2='2-'+first.name+'-1';
addEntry(repo,7,()=>({type:'mark',id:id2,mark:mark('follow-up',{card:'card-repeat',at:'2026-12-22T01:00:00Z'})}));
decision('card-repeat',R.markQuestion(readRecord(repo,7),id2,mark('follow-up',{card:'card-repeat',at:'2026-12-22T01:00:00Z'})),'approve',null,'',{answer:{answeredAt:later,answeredBy:'client',answeredBySession:'gone',ownerMessage:undefined}});
await tried('repeated fault: no on old id, unproven yes on new id','The override does not answer this. #7: '+id2+' is '+id+' again, and the owner said no to this fault. Fix it. See change settle <pr>, or run change review <pr>.');
// A later no whose reply step has not finished yet (decision step completed, workflow_runs still running) still stops the merge.
forget(); const inflight=risk(); answer('risk',inflight,'reject',after);
sql("UPDATE transcript SET event=json_set(event,'$.status','running','$.result',NULL) WHERE event->>'$.id'='card-risk'");
await tried('no, still being delivered',stops(id+': '));
// Fixed after the no. The answer about another finding, 1-<name>-10, is not this one's.
forget(); const asked=risk(); answer('risk',asked,'reject',after);
addEntry(repo,7,()=>({type:'mark',id,mark:mark('fixed')})); await tried('no, then fixed','merged');
forget(); risk(); answer('other',{...asked,key:asked.key.replace(id+'-',id+'0-')},'reject',after); await tried('no, about another finding','merged');
// Without an override an unanswered card and an earlier no still stop the merge.
forget(); risk(); await reject('',/The review is not complete\. .*Await owner decision card-risk/,[7],'',{change:null});
answer('risk',asked,'reject',before); await reject('',/The review is not complete\. .*An answered owner card/,[7],'',{change:null});
// A newer head that nobody reviewed.
forget(); risk(); answer('risk',asked,'reject',after);
data[7]=pin(commit('newer',head,{'price.py':"print('a  b')\n"}));
await tried('no, on an older head',stops(id+': '));
same(got,want);
""")

    def test_executable_change_forwards_notify_thread_id(self):
        self.journey(r"""
flush();
execFileSync(path.join(bin, 'land'), ['7','--objection-routine'], {
  cwd: projectPath,
  env: { ...process.env, T3CODE_THREAD_ID: 'lead-thread-123' },
});
const launch = JSON.parse(fs.readFileSync(file('launch'), 'utf8'));
assert.equal(launch.notifyThreadId, 'lead-thread-123');
assert.equal(launch.objectionUrgent,false);
const payload=registered.find(w=>w.name==='land').opts.payload;
for(const field of Object.keys(launch)) assert(field in payload,field+' is missing from the land workflow input');
""")

    def test_silent_notice_suppresses_routine_end_notices_and_preserves_default(self):
        self.journey(r"""
flush();
const silentEnv = { ...process.env, T3CODE_THREAD_ID: 'lead-thread', CHANGE_SILENT_NOTICE: '1' };
const defaultEnv = { ...process.env, T3CODE_THREAD_ID: 'lead-thread' };
delete defaultEnv.CHANGE_SILENT_NOTICE;

const helpText = execFileSync(path.join(bin, 'change'), ['--help'], { cwd: projectPath, env: defaultEnv, encoding: 'utf8' });
assert.match(helpText, /CHANGE_SILENT_NOTICE=1/);

const wfLogPath = path.join(tmpState, 'agent-ops', 'workflows.jsonl');
const wfRows = () => fs.existsSync(wfLogPath)
  ? fs.readFileSync(wfLogPath, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse)
  : [];
const reviewPayload = registered.find(w => w.name === 'review').opts.payload;
const landPayload = registered.find(w => w.name === 'land').opts.payload;
const { mergeStatusFromLines } = loadScenarioTs(path.join(wfDir, 'land.ts'));

async function launchLand(env, args = ['7'], { change = r => r, fault = '' } = {}) {
  data.fault = fault;
  flush();
  fs.writeFileSync(file('calls'), '');
  fs.rmSync(t3SendLog, { force: true });
  fs.rmSync(file('plane'), { force: true });
  fs.rmSync(file('launch'), { force: true });
  if (change) reviewed(7, change);
  execFileSync(path.join(bin, 'land'), args, { cwd: projectPath, env });
  const payload = JSON.parse(fs.readFileSync(file('launch'), 'utf8'));
  for (const field of Object.keys(payload)) assert(field in landPayload, field + ' is missing from the land workflow input');
  const id = 'launched-land-' + (++seq);
  const out = await going('land', payload, id);
  const trace = log().filter(r => r.change_id === payload.change_id);
  return { ...out.result, id, payload, trace, sends: threadSends() };
}

const defaultReview = await review(7, defaultEnv);
const defaultReviewLaunch = JSON.parse(fs.readFileSync(file('launch'), 'utf8'));
assert.equal('silentNotice' in defaultReviewLaunch, false);
assert.equal(defaultReview.outcome, 'reviewed');
assert.equal(defaultReview.sends.length, 1);
assert.equal(defaultReview.sends[0].thread, 'lead-thread');
assert.match(defaultReview.sends[0].body, /ended: reviewed\./);
assert(defaultReview.sends[0].body.includes(defaultReview.summary));
assert(defaultReview.trace.some(r => r.action === 'review' && r.stage === 'result' && r.outcome === 'reviewed'));

const silentReview = await review(7, silentEnv);
const silentReviewLaunch = JSON.parse(fs.readFileSync(file('launch'), 'utf8'));
assert.equal(silentReviewLaunch.silentNotice, true);
for (const field of Object.keys(silentReviewLaunch)) assert(field in reviewPayload, field + ' is missing from the review workflow input');
assert.equal(silentReview.outcome, 'reviewed');
assert.deepEqual(silentReview.sends, []);
assert(silentReview.trace.some(r => r.action === 'review' && r.stage === 'result' && r.outcome === 'reviewed'));
assert(silentReview.trace.some(r => r.action === 'end-notice' && r.outcome === 'skipped' && r.detail === 'silentNotice'));
assert(wfRows().some(r => r.workflow === 'review' && r.run === silentReviewLaunch.change_id && r.stage === 'end-notice' && r.outcome === 'notify-suppressed' && r.reason === 'silentNotice'));

fs.rmSync(t3SendLog, { force: true });
await endOfRun('review', { project: 'p', projectPath, repo, pr: 7, change_id: 'silent-rev-cancel', notifyThreadId: 'lead-thread', silentNotice: true }, 'cancelled', 'silent-rev-cancel-run');
assert.deepEqual(threadSends(), []);
assert(log().some(r => r.change_id === 'silent-rev-cancel' && r.action === 'review' && r.stage === 'result' && r.outcome === 'cancelled'));
assert(log().some(r => r.change_id === 'silent-rev-cancel' && r.action === 'end-notice' && r.outcome === 'skipped' && r.detail === 'silentNotice'));
assert(wfRows().some(r => r.workflow === 'review' && r.run === 'silent-rev-cancel' && r.stage === 'end-notice' && r.outcome === 'notify-suppressed' && r.reason === 'silentNotice'));

const savedSeats = process.env.SEAT_MODELS_PATH;
process.env.SEAT_MODELS_PATH = seatFile(m => m.reviewers = [first, second]);
try {
  const earlyCommit = commit('silent-early', head, { 'price.py': "print('a  b')\n" });
  data[7] = pin(earlyCommit);
  says = name => ({ findings: name === first.name ? [note({ serious: true }), note({ key: 'line-1', breaks: 'Misses line 1 detail.', serious: false })] : [] });
  const earlySerious = await review(7, silentEnv);
  assert.equal(earlySerious.outcome, 'reviewed');
  assert.equal(earlySerious.sends.length, 1);
  assert.equal(earlySerious.sends[0].thread, 'lead-thread');
  assert.match(earlySerious.sends[0].body, /found 1 serious so far/);
  assert.match(earlySerious.sends[0].body, /Mark nothing until the review run finishes; silent mode sends no end notice\./);
  assert.doesNotMatch(earlySerious.sends[0].body, /until the notice that the review ended/);
  assert.doesNotMatch(earlySerious.sends[0].body, /ended: reviewed/);

  const seriousId = earlySerious.record.findings.find(f => f.reviewer === first.name && f.serious).id;
  const minorId = earlySerious.record.findings.find(f => f.reviewer === first.name && !f.serious).id;
  cli('settle', '7', seriousId, 'declined', 'price.py:1 is intentional.');
  cli('settle', '7', minorId, 'fixed', 'Repaired.');
  const secondCommit = commit('silent-circles', earlyCommit, { 'price.py': "print('a   b')\n" });
  data[7] = pin(secondCommit);
  says = name => ({ findings: name === first.name ? [note({ key: minorId, breaks: 'Still misses line 1 detail.', serious: false })] : [] });
  const earlyCircles = await review(7, silentEnv);
  assert.equal(earlyCircles.outcome, 'reviewed');
  assert.equal(earlyCircles.sends.length, 1);
  assert.equal(earlyCircles.sends[0].thread, 'lead-thread');
  assert.match(earlyCircles.sends[0].body, /going in circles/);
  assert.match(earlyCircles.sends[0].body, /Mark nothing until the review run finishes; silent mode sends no end notice\./);
  assert.doesNotMatch(earlyCircles.sends[0].body, /until the notice that the review ended/);
  assert.doesNotMatch(earlyCircles.sends[0].body, /ended: reviewed/);
} finally {
  process.env.SEAT_MODELS_PATH = savedSeats;
  data[7] = pin(head);
  says = () => ({});
}

const defaultRefused = await launchLand(defaultEnv, ['7'], { change: withFinding({ serious: true }) });
assert.equal('silentNotice' in defaultRefused.payload, false);
assert.equal(defaultRefused.outcome, 'refused');
assert.equal(defaultRefused.sends.length, 1);
assert.equal(defaultRefused.sends[0].thread, 'lead-thread');
assert.match(defaultRefused.sends[0].body, /ended: refused\./);
assert(defaultRefused.sends[0].body.includes(defaultRefused.summary));
assert(defaultRefused.trace.some(r => r.action === 'end-notice' && r.outcome === 'sent'));

const explicitFalseRefused = await reject('', /./, [7], '', { notifyThreadId: 'lead-thread', silentNotice: false, change: withFinding({ serious: true }) });
assert.equal(explicitFalseRefused.sends.length, 1);
assert.equal(explicitFalseRefused.sends[0].thread, 'lead-thread');
assert.match(explicitFalseRefused.sends[0].body, /ended: refused\./);
assert(explicitFalseRefused.sends[0].body.includes(explicitFalseRefused.summary));
assert(explicitFalseRefused.trace.some(r => r.action === 'end-notice' && r.outcome === 'sent'));

const defaultMerged = await launchLand(defaultEnv, ['7']);
assert.equal('silentNotice' in defaultMerged.payload, false);
assert.equal(defaultMerged.outcome, 'merged');
assert.equal(defaultMerged.sends.length, 1);
assert.equal(defaultMerged.sends[0].thread, 'coord-thread');
assert.match(defaultMerged.sends[0].body, /Merged /);
assert(defaultMerged.sends[0].body.includes(data[7].title));
assert(defaultMerged.sends[0].body.includes(`https://github.com/${repo}/pull/7`));

const silentRefused = await launchLand(silentEnv, ['7'], { change: withFinding({ serious: true }) });
assert.equal(silentRefused.payload.silentNotice, true);
assert.equal(silentRefused.payload.notifyThreadId, 'lead-thread');
assert.equal(silentRefused.outcome, 'refused');
assert.deepEqual(silentRefused.sends, []);
assert(silentRefused.trace.some(r => r.action === 'land' && r.stage === 'result' && r.outcome === 'refused'));
assert(silentRefused.trace.some(r => r.action === 'end-notice' && r.outcome === 'skipped' && r.detail === 'silentNotice'));
assert(wfRows().some(r => r.workflow === 'land' && r.run === silentRefused.payload.change_id && r.stage === 'end-notice' && r.outcome === 'notify-suppressed' && r.reason === 'silentNotice'));

fs.rmSync(t3SendLog, { force: true });
await endOfRun('land', { project: 'p', projectPath, repo, prs: [7], heads: [head], override: '', change_id: 'silent-land-cancel', notifyThreadId: 'lead-thread', silentNotice: true }, 'cancelled', 'silent-land-cancel-run');
assert.deepEqual(threadSends(), []);
assert(log().some(r => r.change_id === 'silent-land-cancel' && r.action === 'end-notice' && r.outcome === 'skipped' && r.detail === 'silentNotice'));
assert(wfRows().some(r => r.workflow === 'land' && r.run === 'silent-land-cancel' && r.stage === 'end-notice' && r.outcome === 'notify-suppressed' && r.reason === 'silentNotice'));

fs.rmSync(t3SendLog, { force: true });
appendRow({ ts: new Date().toISOString(), change_id: 'silent-land-partial', action: 'land', stage: 'merge', outcome: 'ok', duration_ms: 1, run: 'silent-land-partial-run', repo, prs: [7], step: 'merge' });
await endOfRun('land', { project: 'p', projectPath, repo, prs: [7], heads: [head], override: '', change_id: 'silent-land-partial', notifyThreadId: 'lead-thread', silentNotice: true }, 'failed', 'silent-land-partial-run');
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread');
assert.match(threadSends()[0].body, /Merged, but the last steps did not all run/);

fs.rmSync(t3SendLog, { force: true });
appendRow({ ts: new Date().toISOString(), change_id: 'silent-land-unknown', action: 'land', stage: 'merge', outcome: 'sending', duration_ms: 1, run: 'silent-land-unknown-run', repo, prs: [7] });
await endOfRun('land', { project: 'p', projectPath, repo, prs: [7], heads: [head], override: '', change_id: 'silent-land-unknown', notifyThreadId: 'lead-thread', silentNotice: true }, 'failed', 'silent-land-unknown-run');
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread');
assert.match(threadSends()[0].body, /merge status unknown/);

const silentMerged = await launchLand(silentEnv, ['7']);
assert.equal(silentMerged.payload.silentNotice, true);
assert.equal(silentMerged.outcome, 'merged');
assert.deepEqual(silentMerged.sends, []);
assert(silentMerged.trace.some(r => r.action === 'land' && r.stage === 'result' && r.outcome === 'merged'));
assert(silentMerged.trace.some(r => r.action === 'land' && r.stage === 'after-merge' && r.step === 'tell-coordinator' && r.outcome === 'skipped' && r.detail === 'silentNotice'));
assert(!silentMerged.trace.some(r => r.step === 'tell-coordinator' && r.outcome === 'ok'));
assert(wfRows().some(r => r.workflow === 'land' && r.run === silentMerged.id && r.action === 'merge-receipt' && r.outcome === 'skipped' && r.reason === 'silentNotice'));
const rawLines = fs.readFileSync(path.join(dir, 'actions.jsonl'), 'utf8').trim().split('\n');
const silentStatus = mergeStatusFromLines(rawLines, silentMerged.id);
assert.equal(silentStatus.told, false);
assert.equal(silentStatus.handled, true);

fs.rmSync(t3SendLog, { force: true });
await endOfRun('land', silentMerged.payload, 'cancelled', silentMerged.id);
assert.deepEqual(threadSends(), []);

reviewed(7);
fs.rmSync(t3SendLog, { force: true });
const silentAtReceipt = await stopAt('receipt', 'land', [7], { notifyThreadId: 'lead-thread', silentNotice: true });
t3Runs({ [silentAtReceipt.id]: ended });
await endOfRun('land', silentAtReceipt.payload, 'cancelled', silentAtReceipt.id);
assert.deepEqual(threadSends(), []);

reviewed(7);
fs.rmSync(t3SendLog, { force: true });
const silentBeforeOwner = await stopAt('tell-main-serious', 'land', [7], { notifyThreadId: 'lead-thread', silentNotice: true });
t3Runs({ [silentBeforeOwner.id]: ended });
await endOfRun('land', silentBeforeOwner.payload, 'cancelled', silentBeforeOwner.id);
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread');
assert.match(threadSends()[0].body, /Merged, but the last steps did not all run/);

reviewed(7, marked('declined', {}, { serious: true }));
fs.rmSync(t3SendLog, { force: true });
const readFailRun = await stopAt('tell-coordinator', 'land', [7]);
const origReadFileSync = fs.readFileSync;
let injectedReadFail = false;
let actionReads = 0;
fs.readFileSync = (...args) => {
  if (!injectedReadFail && String(args[0]).endsWith('actions.jsonl') && ++actionReads === 2) {
    injectedReadFail = true;
    throw Object.assign(Error('EIO: transient read failure'), { code: 'EIO' });
  }
  return origReadFileSync(...args);
};
let readFailResult;
try {
  readFailResult = await resume(readFailRun);
} finally {
  fs.readFileSync = origReadFileSync;
}
assert.equal(injectedReadFail, true);
assert.equal(readFailResult.outcome, 'merged');
assert(readFailResult.trace.some(r => r.step === 'tell-coordinator' && r.outcome === 'refused' && /EIO: transient read failure/.test(r.reason)));
assert(readFailResult.trace.some(r => r.step === 'tell-main-serious' && r.outcome === 'ok'));
assert(readFailResult.trace.some(r => r.action === 'land' && r.stage === 'result' && r.outcome === 'merged'));
assert.equal(readFailResult.sends.length, 1);
assert.equal(readFailResult.sends[0].thread, mainThread);

const silentWithFollowUp = await launchLand(silentEnv, ['7'], { change: marked('follow-up', { reason: 'Track later.' }) });
assert.equal(silentWithFollowUp.outcome, 'merged');
assert.equal(silentWithFollowUp.sends.length, 1);
assert.equal(silentWithFollowUp.sends[0].thread, 'coord-thread');
assert.match(silentWithFollowUp.sends[0].body, /Findings for a follow-up/);
assert(silentWithFollowUp.trace.some(r => r.step === 'tell-coordinator' && r.outcome === 'ok'));

const silentWithOldFault = await launchLand(silentEnv, ['7'], { change: withFinding({ serious: true, already: true }) });
assert.equal(silentWithOldFault.outcome, 'merged');
assert.equal(silentWithOldFault.sends.length, 1);
assert.match(silentWithOldFault.sends[0].body, /Faults from before this change/);

const opsDir = path.join(tmpState, 'agent-ops');
fs.mkdirSync(opsDir, { recursive: true });
fs.writeFileSync(path.join(opsDir, 'notice-minutes'), 'catch-up');
try {
  const silentCatchUp = await launchLand(silentEnv, ['7']);
  assert.equal(silentCatchUp.outcome, 'merged');
  assert.deepEqual(silentCatchUp.sends, []);
  const savedCoord = JSON.parse(fs.readFileSync(path.join(opsDir, 'waiting-coordinator.json'), 'utf8'));
  assert(savedCoord.some(entry => /Merged Price/.test(entry.text)), JSON.stringify(savedCoord));
} finally {
  fs.rmSync(path.join(opsDir, 'notice-minutes'), { force: true });
  fs.rmSync(path.join(opsDir, 'waiting-coordinator.json'), { force: true });
}

fs.rmSync(file('decision'), { force: true });
const reserved = { ...record, lines: ['1. Buy a disk for $12.', '2. Include the second file.'], approve: 'Order the disk today.', exceptions: ['spend'], card: 'spend' };
reserved.sha256 = hashIntent(reserved);
decision('spend', question(reserved), 'approve', 'approve');
fs.writeFileSync(path.join(dir, 'intents', reserved.sha256 + '.json'), JSON.stringify(reserved));
const origBody = data[7].body;
data[7].body = origBody.replace(record.sha256, reserved.sha256);
const silentCard = await launchLand(silentEnv, ['7']);
data[7].body = origBody;
assert.equal(silentCard.payload.silentNotice, true);
assert.equal(silentCard.payload.notifyThreadId, 'lead-thread');
assert.equal(silentCard.outcome, 'refused');
assert.match(silentCard.summary, /Await owner decision/);
assert.deepEqual(silentCard.sends, []);
const openedCard = JSON.parse(fs.readFileSync(file('decision'), 'utf8'));
assert.equal(openedCard.decision, 'Allow spend for this change?');
assert.equal(openedCard.replyThreadId, 'lead-thread');
""")

    def test_the_answer_to_a_card_goes_to_the_thread_that_asked(self):
        self.journey(r"""
const asked=()=>JSON.parse(fs.readFileSync(file('decision')));
const reserved={...record,lines:['1. Buy a disk for $12.','2. Include the second file.'],approve:'Order the disk today.',exceptions:['protected-paths','spend'],card:'spend'};
reserved.sha256=hashIntent(reserved); decision('spend',question(reserved),'approve','approve');
fs.writeFileSync(path.join(dir,'intents',reserved.sha256+'.json'),JSON.stringify(reserved));
data[7].body=data[7].body.replace(record.sha256,reserved.sha256);
// The Coordinator's own thread is known here, so a card must not name it as the thread that asked.
process.env.AGENT_COORDINATOR_THREAD_ID='coordinator-thread';
for(const notifyThreadId of ['lead-thread','mcp:launch:lead']){
 await reject('',/Await owner decision/,[7],'',{notifyThreadId});
 assert.equal(asked().decision,'Allow spend for this change?');
 assert.equal(asked().choices[0].description,'Allow spend and continue');
 assert.match(asked().background,/PR #7 .*separate approval/);
 assert.doesNotMatch(asked().background,/protected-paths/);
 assert.equal(asked().replyThreadId,notifyThreadId);
}
for(const extra of [{},{notifyThreadId:'not a thread'}]){
 await reject('',/Await owner decision/,[7],'',extra);
 assert(!('replyThreadId' in asked()),JSON.stringify(extra));
}
event('decision',{id:'already-open',status:'waiting',request:asked()});
await reject('',/Await owner decision/,[7]);
reviewed(7,withFinding({serious:true}));
const settle=env=>execFileSync(kit,['settle','7','1-'+first.name+'-1','declined','It is meant to.','--owner','--question','Keep this behavior as it is?','--context','The reviewer found a change in the search order.','--approve','Merge now with this behavior','--reject','Hold the merge and change it','--happened','2026-01-02 Reviewer flagged keeping line 2 behavior.','--today','Waiting for your decision on keeping this behavior.'],{cwd:projectPath,env:{...process.env,...env}});
settle({T3CODE_THREAD_ID:'lead-thread'});
checkQuestion(record.story.what,'It loses a space.','It is meant to.','change in the search order');
assert.match(asked().readerText,/change in the search order[\s\S]*\*\*Keep this behavior as it is\?\*\*[\s\S]*Full record/);
assert.match(asked().key,/^land-finding-/); assert.equal(asked().replyThreadId,'lead-thread');
assert.match(asked().background,/Order search keeps spaces.*2026-01-02 Reviewer flagged keeping line 2 behavior/);
settle({});
assert.match(asked().key,/^land-finding-/); assert(!('replyThreadId' in asked()));
const request=(source,env)=>{ fs.writeFileSync(file('intent.json'),JSON.stringify({...record,source,examples:['You type a price and its spaces stay.']}));
 execFileSync(kit,['intent','intent.json','--ask'],{cwd:projectPath,env:{...process.env,...env}}); };
request('owner-asked-by-an-agent',{T3CODE_THREAD_ID:'lead-thread'});
assert.match(asked().key,/^land-intent-/); assert.equal(asked().replyThreadId,'lead-thread');
request('owner-asked-by-hand',{});
assert.match(asked().key,/^land-intent-/); assert(!('replyThreadId' in asked()));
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
const sending = JSON.stringify({ run: 'r1', action: 'land', stage: 'merge', outcome: 'sending' });
assert.equal(mergeStatusFromLines([sending], 'r1').status, 'unknown');
assert.equal(mergeStatusFromLines([mergeStep, sending], 'r1').status, 'merged');
assert.equal(mergeStatusFromLines(['{broken r1'], 'r1').status, 'unknown');
assert.equal(mergeStatusFromLines(['"r1"'], 'r1').status, 'unknown');
assert.equal(mergeStatusFromLines(['{broken other'], 'r1').status, 'unmerged');
// Everyone was told: both steps are done, or the one step of a run from before there were two.
const status = (...steps) => mergeStatusFromLines([mergeStep, ...steps.map(([step, outcome, detail]) => JSON.stringify({ run: 'r1', action: 'land', stage: 'after-merge', outcome, step, ...(detail ? { detail } : {}) }))], 'r1');
const told = (...steps) => status(...steps).told;
const handled = (...steps) => status(...steps).handled;
same([told(['tell-coordinator', 'ok']), told(['tell-main-serious', 'ok']), told(['tell-coordinator', 'refused'], ['tell-main-serious', 'ok']),
  told(['tell-coordinator', 'ok'], ['tell-main-serious', 'ok']), told(['tell-main', 'ok'])], [false, false, false, true, true]);
same([
  [told(['tell-coordinator', 'skipped', 'silentNotice'], ['tell-main-serious', 'ok']), handled(['tell-coordinator', 'skipped', 'silentNotice'], ['tell-main-serious', 'ok'])],
  [told(['tell-coordinator', 'skipped', 'silentNotice']), handled(['tell-coordinator', 'skipped', 'silentNotice'])],
  [told(['tell-coordinator', 'skipped', 'silentNotice'], ['tell-main-serious', 'refused']), handled(['tell-coordinator', 'skipped', 'silentNotice'], ['tell-main-serious', 'refused'])],
  [told(['tell-coordinator', 'skipped'], ['tell-main-serious', 'ok']), handled(['tell-coordinator', 'skipped'], ['tell-main-serious', 'ok'])],
  [told(['tell-coordinator', 'refused'], ['tell-main-serious', 'ok']), handled(['tell-coordinator', 'refused'], ['tell-main-serious', 'ok'])],
  [told(['tell-coordinator', 'ok'], ['tell-main-serious', 'ok']), handled(['tell-coordinator', 'ok'], ['tell-main-serious', 'ok'])],
  [told(['tell-main', 'ok']), handled(['tell-main', 'ok'])],
], [[false, true], [false, false], [false, false], [false, false], [false, false], [true, true], [true, true]]);
// Valid merge marker wins over corrupt lines in either line order.
assert.equal(mergeStatusFromLines(['{broken r1', mergeStep], 'r1').status, 'merged');
assert.equal(mergeStatusFromLines([mergeStep, '{broken r1'], 'r1').status, 'merged');
console.log(JSON.stringify({ ok: true }));
""")["ok"])

    def test_silent_notice_classification_pure(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert = require('node:assert/strict');
const { shouldSuppressNonMergeNotice, shouldSkipMergeReceipt, tellStepOutcome } = loadScenarioTs(path.join(wfDir, 'land.ts'));
const { earlyWaitNote } = loadScenarioTs(path.join(wfDir, 'review.ts'));

assert.equal(earlyWaitNote(true), 'Mark nothing until the review run finishes; silent mode sends no end notice.');
assert.equal(earlyWaitNote(false), 'Mark nothing until the notice that the review ended.');
assert.equal(earlyWaitNote(undefined), 'Mark nothing until the notice that the review ended.');

same([
  shouldSuppressNonMergeNotice(true, 'unmerged'),
  shouldSuppressNonMergeNotice(true, 'merged'),
  shouldSuppressNonMergeNotice(true, 'unknown'),
  shouldSuppressNonMergeNotice(false, 'unmerged'),
  shouldSuppressNonMergeNotice(undefined, 'unmerged'),
], [true, false, false, false, false]);

const baseReceipt = { silentNotice: true, toOwner: false, override: false, hasLeftOut: false, hasCloseNote: false, hasOpen: false };
assert.equal(shouldSkipMergeReceipt(baseReceipt), true);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, silentNotice: false }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, silentNotice: undefined }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, toOwner: true }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, override: true }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, hasLeftOut: true }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, hasCloseNote: true }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, hasOpen: true }), false);
assert.equal(shouldSkipMergeReceipt({ ...baseReceipt, override: true, hasLeftOut: true, hasCloseNote: true, hasOpen: true }), false);

same(tellStepOutcome({ skippedSilent: true, delivered: false }), { outcome: 'skipped', detail: 'silentNotice' });
same(tellStepOutcome({ skippedSilent: true, delivered: true }), { outcome: 'ok' });
same(tellStepOutcome({ skippedSilent: false, delivered: true }), { outcome: 'ok' });
same(tellStepOutcome({ skippedSilent: false, delivered: false }), { outcome: 'ok' });
console.log(JSON.stringify({ ok: true }));
""")["ok"])

    def test_attempts_from_lines_pure(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const {attemptsFrom}=loadScenarioTs(path.join(wfDir,'land.ts'));
const repo='cartwmic/dotfiles';
const row=(fields)=>JSON.stringify({repo,...fields});
const start=(run,prs=['7'],extra={})=>row({action:'change-land',stage:'result',outcome:'ok',run,prs,...extra});
const ended=(run,outcome)=>row({action:'end-notice',stage:'notify',outcome:'sent',run_outcome:outcome,run,prs:[7]});
const count=(...lines)=>attemptsFrom(lines,repo,[7],'now');
same(count(start('now')),1,'its own start counts once');
same(count(start('a'),ended('a','cancelled'),start('b'),ended('b','failed'),start('now')),3,'a cancelled and a failed run count');
same(count(start('a'),row({action:'land',stage:'result',outcome:'refused',run:'a',prs:[7]}),start('now')),2,'a refused run counts once');
same(count(start('a',['7','8']),start('b',['8']),start('c',['7'],{repo:'cartwmic/scratch'}),start('d',['7'],{outcome:'refused'})),2,'only starts for this PR');
same(count('{broken "change-land"','',start('a')),2,'a broken line is passed over');
console.log(JSON.stringify({ok:true}));
""")["ok"])

    def test_suspend_does_not_send_cancel_notice_and_real_end_does(self):
        self.journey(r"""
const payload = { project: 'p', projectPath, repo, prs: [7], heads: [head], override: '', change_id: 'susp-1', notifyThreadId: 'lead-thread-susp' };
flush(); fs.writeFileSync(file('calls'), ''); fs.rmSync(t3SendLog, { force: true });
reviewed(7);
const asked = '2026-12-01T00:00:00.000Z';
fs.appendFileSync(path.join(dir, 'actions.jsonl'), JSON.stringify({ ts: asked, change_id: 'susp-1', action: 'land', stage: 'load', outcome: 'ok', duration_ms: 1 }) + '\n');
script.suspendStepAt = name => name === 'land';
const suspended = await runUntilSuspended('land', payload);
assert.equal(suspended.suspended, true);
assert(suspended.runId, 'expected generated runId');
assert.equal(threadSends().length, 0, 'a suspended run must not send a bogus cancelled end-notice');
// Completed outcome from T3 onEnd sends nothing extra.
await endOfRun('land', payload, 'completed', suspended.runId);
assert.equal(threadSends().length, 0);
// Real cancel fires end-notice once to notifyThreadId (proving suspend did not burn the reservation).
await endOfRun('land', payload, 'cancelled', suspended.runId);
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread-susp');
assert.match(threadSends()[0].body, /ended: cancelled/);
assert(threadSends()[0].body.endsWith('\nJob: as lead-thread-susp at ' + asked + '\nSeat: as lead-thread-susp'), 'the job the lead had when it asked');
// Unexpected failure also sends one end-notice.
fs.rmSync(t3SendLog, { force: true });
const failPayload = { ...payload, change_id: 'fail-1' };
await endOfRun('land', failPayload, 'failed', 'fail-run-1');
assert.equal(threadSends().length, 1);
assert.equal(threadSends()[0].thread, 'lead-thread-susp');
assert.match(threadSends()[0].body, /ended: failed/);
// Drive a real land run through merge and suspend before receipt; cancel/fail must send zero retry notices.
fs.writeFileSync(file('calls'), ''); fs.rmSync(t3SendLog, { force: true });
const receipt = await stopAt('receipt', 'land');
assert.equal(lastStep(),'stopped at receipt');
const postMerge = { runId: receipt.id };
const pmTrace = log().filter(r => r.run === postMerge.runId);
assert(pmTrace.some(r => r.action === 'land' && r.stage === 'merge' && r.outcome === 'ok' && r.step === 'merge'));
assert(!pmTrace.some(r => r.stage === 'result'));
await endOfRun('land', { ...payload, change_id: 'pm-1' }, 'cancelled', postMerge.runId);
await endOfRun('land', { ...payload, change_id: 'pm-1' }, 'failed', postMerge.runId);
assert.equal(threadSends().filter(s => !/^Merged /.test(s.body)).length, 0, 'real merge-step-ok without receipt must suppress non-merge retry notice');
script.suspendStepAt = null;
// The same merged run when the log's folder cannot be read. A file in its place works for root too.
fs.renameSync(dir, dir + '-aside'); fs.writeFileSync(dir, '');
try { await endOfRun('land', { ...payload, change_id: 'pm-1' }, 'cancelled', postMerge.runId); }
finally { fs.rmSync(dir); fs.renameSync(dir + '-aside', dir); }
assert.match(threadSends().at(-1).body, /merge status unknown \(read-error:ENOTDIR\)[^]*check GitHub before retrying/);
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

    def test_land_stops_until_the_review_is_complete(self):
        self.journey(r"""
await reject('',/#7: there is no review\. See change settle/,[7],'',{change:null});
reviewed(7);
const old=data[7];
data[7]=pin(commit('newer',head,{'price.py':"print('a  b')\n"}));
await reject('',/last review is for .*, not /,[7],'',{change:null});
data[7]=old;
const id='1-'+first.name+'-1';
await reject('',new RegExp(id+' is not marked'),[7],'',{change:withFinding({serious:true})});
await reject('',/marked fixed but not rechecked/,[7],'',{change:marked('fixed',{},{serious:true})});
await reject('',/declined without a reason/,[7],'',{change:r=>{const n=marked('declined',{},{serious:true})(r);n.marks[id].reason=' ';return n;}});
await reject('',new RegExp('^(?!.*'+first.name+').*'+second.name+' has not finished'),[7],'',{change:r=>{
 r.rounds[0].reviewers=r.rounds[0].reviewers.filter(x=>x.name!==second.name); return r;}});
// In a batch only the PR itself is stopped.
const other=await land('',[7,8],'',{change:r=>r.pr===8?withFinding({serious:true})(r):r});
assert.equal(other.outcome,'merged',JSON.stringify(other)); assert.match(other.summary,new RegExp('^[a-f0-9]{40}\\. Left out: #8: The review is not complete\\. #8: '+id+' is not marked'));
await reject('red',/ci-ok/);
// A record that cannot be read is not a missing review.
fs.writeFileSync(path.join(recordDir(7),'2.json'),'{"type":');
await reject('',/review record .*\/2\.json cannot be read/,[7],'',{change:null});
// A mark the owner has to approve.
const risky=marked('declined',{card:'risk'},{serious:true});
await reject('',/Await owner decision risk/,[7],'',{change:risky});
decision('risk',R.markQuestion(readRecord(repo,7),id,mark('declined')),'approve','yes');
assert.equal((await land('',[7],'',{change:risky})).outcome,'merged');
await reject('',/does not match/,[7],'',{change:marked('declined',{card:'risk',reason:'Something else.'})});
// The review is read again just before the merge.
reviewed(7);
const testing=await stopAt('full-ci','land');
addEntry(repo,7,r=>({type:'answer',round:1,reviewer:r.rounds[0].reviewers[0],findings:[note({serious:true})]}));
const {result}=await testing.answer();
assert.match(result.summary,/is not marked/);
assert.equal(log().findLast(r=>r.stage==='result').failed_stage,'merge');
""")

    def test_only_the_serious_finding_of_five_needs_an_answer(self):
        self.journey(r"""
const small=['It is slow.','The name is odd.','A comment is stale.','The help is long.'], loss='Saving loses the last value.';
fs.rmSync(file('decision'),{force:true});
says=()=>({findings:[...small.map(breaks=>note({breaks})),note({breaks:loss,serious:true})]});
const seen=await review();
assert.match(seen.sends.at(-1).body,/: 1 findings to answer, 4 that stop nothing\. .*change settle 7 and mark each one that says NOT MARKED\. Repair the cause in every place where it does harm, not only the example\.$/);
const id='1-'+first.name+'-5', list=cli('settle','7');
for(const [i,breaks] of small.entries()) assert.match(list,new RegExp('1-'+first.name+'-'+(i+1)+' \\| no mark needed \\| .*'+breaks));
assert.match(list,new RegExp(id+' \\| NOT MARKED \\| serious \\| .*'+loss));
assert.match(list,new RegExp('Still open for [0-9a-f]{9}: '+id+' is not marked$'));
await reject('',new RegExp('#7: '+id+' is not marked\\. '),[7],'',{change:null});
assert.match(cli('settle','7',id,'declined','price.py:1 keeps it.'),/is complete/);
const merged=await land('',[7],'',{change:null});
assert.equal(merged.outcome,'merged',JSON.stringify(merged));
// The small ones are not lost: the Coordinator reads them after the merge.
assert(merged.sends[0].body.endsWith(['Findings left as they are:','#7 (serious): '+loss+' (price.py:1 keeps it.)','Findings nobody marked:',...small.map(breaks=>'#7: '+breaks)].join('\n')),merged.sends[0].body);
same(merged.sends.map(s=>s.thread),['coord-thread',mainThread]); assert(!merged.sends[1].body.includes(small[0]));
assert(!fs.existsSync(file('decision')),'no owner card');
// The serious one marked fixed has to be read again.
await reject('',new RegExp('#7: '+id+' is marked fixed but not rechecked\\. '),[7],'',{change:()=>R.addMark(seen.record,id,mark('fixed'))});
// Small ones alone stop nothing.
assert.equal((await land('',[7],'',{change:withFinding()})).outcome,'merged');
""")

    def test_the_lead_hears_of_the_first_serious_finding_while_others_still_read(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const early=/found 1 serious so far\. Read it with change settle 7 and start the repair\. The other reviewers still read [0-9a-f]{9}\. Mark nothing until/;
const bodies=async(...rows)=>{ says=name=>({findings:name===first.name?rows:[]}); const {outcome,sends}=await review(7,{T3CODE_THREAD_ID:'lead-thread'}); assert.equal(outcome,'reviewed');
 same([...new Set(sends.map(s=>s.thread))],['lead-thread']); return sends.map(s=>s.body); };
const [one,end,...rest]=await bodies(note({serious:true}),note({breaks:'It is slow.'}));
assert.match(one,early); assert(one.startsWith(repo+'#7: '+first.name)); assert.match(end,/ended: reviewed/); same(rest,[]);
for(const body of [one,end]) assert(body.endsWith('\nJob: AGENT-467\nSeat: as lead-thread'),body);
// Not for a small one, one that was there before, one that never happens, or when nobody else reads.
data[7]=pin(commit('again',head,{'price.py':"print('a  b')\n"}));
assert.equal((await bodies(note({breaks:'It is odd.'}),note({serious:true,already:true}),note({serious:true,happens:''}))).length,1);
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first]);
data[7]=pin(commit('and-again',head,{'price.py':"print('a   b')\n"}));
assert.equal((await review()).outcome,"refused");
""")

    def test_the_lead_reads_the_fault_while_another_reviewer_hangs(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=name=>({findings:name===first.name?[note({serious:true})]:[]});
const early=()=>threadSends().filter(({body})=>/found 1 serious so far/.test(body)).length===1;
let settled=''; const answer=script.reply; script.together=true;
script.reply=(name,opts)=>{
 if(name!=='review-'+second.name) return answer(name,opts);
 // This one answers only after the lead was told and has read the fault.
 let watch; const told=new Promise(done=>{ const look=()=>{ if(early()) done(); }; watch=fs.watch(path.dirname(t3SendLog),look); look(); });
 return told.then(()=>{ watch.close(); settled=cli('settle','7'); return answer(name,opts); });
};
const seen=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.equal(seen.outcome,'reviewed'); assert(settled.includes('1-'+first.name+'-1 | NOT MARKED'),settled); assert.equal(seen.sends.length,2);
""")

    def test_the_lead_hears_early_of_a_misfit_a_second_answer_and_a_repair_that_failed(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
let n=0;
const early=async answers=>{ says=(name,brief,again)=>name===first.name?answers(again):{};
 data[7]=pin(commit('price-'+(++n),data[7].head.sha,{'price.py':"print('a"+' '.repeat(n+1)+"b')\n"}));
 const {sends}=await review(7,{T3CODE_THREAD_ID:'lead-thread'}); return sends.filter(({body})=>/found 1 serious so far/.test(body)).length; };
assert.equal(await early(()=>({fits:false,fitsReason:'It misses line 2.'})),1);
cli('settle','7',doubt(first),'wrong','Line 2 is in price.py:1.','price.py:1');
assert.equal(await early(()=>({findings:[note({serious:true})]})),1);
cli('settle','7','2-'+first.name+'-1','fixed','Repaired.');
// Only the one who raised it reads the repair, so nobody else reads on: the end notice tells it.
assert.equal(await early(()=>({findings:[note({key:'2-'+first.name+'-1',breaks:'It is still so.',serious:false})]})),0);
fs.rmSync(recordDir(7),{recursive:true});
assert.equal(await early(again=>again?{findings:[note({serious:true})]}:{rows:[]}),1);
""")

    def test_review_reads_the_early_report_without_private_asks(self):
        self.journey(r"""
cli('brief');
const form=path.join(dir,'closeouts',record.sha256+'.json');
const out=JSON.parse(fs.readFileSync(form));
out.asked[0].words='private fixture ask 721';
out.seconds=52;
out.observations.personal={kind:'use',version:head,action:'private fixture ask 721',result:'private fixture value 947'};
out.asked[0].evidence=['personal'];
out.observations.use={kind:'use',version:head,action:'Opened the saved price',result:'Both spaces remained'};
out.lines[0].evidence=['use'];
out.observations.live={kind:'installation',version:base,action:'Check installed price',result:''};
out.lines[1].evidence=['live'];
fs.writeFileSync(form,JSON.stringify(out));
const seen=await review();
assert.equal(seen.outcome,'reviewed',JSON.stringify(seen));
assert(seen.agents.length);
for(const {brief} of seen.agents){
 assert(brief.includes('Both spaces remained'));
 assert(brief.includes('Different from this head: '+base));
 assert(brief.includes('OPEN until installation is observed'));
 assert(!brief.includes('private fixture ask 721') && !brief.includes('private fixture value 947'));
}
assert(log().some(row=>row.stage==='evidence'&&row.report_seconds===52&&row.pending===1&&row.other_versions===1));
out.observations.use.result='Both spaces disappeared';
fs.writeFileSync(form,JSON.stringify(out));
const changed=await review();
assert(changed.agents.length>0,'changed evidence was skipped');
assert(changed.agents.every(agent=>agent.brief.includes('Both spaces disappeared')));
out.asked[0].words='different private wording';
fs.writeFileSync(form,JSON.stringify(out));
assert.equal((await review()).agents.length,0);
const problems=[];
for(const length of [109000,121000]){
 out.observations.use.result='y'.repeat(length)+' remaining spaces';
 fs.writeFileSync(form,JSON.stringify(out));
 const long=await review();
 assert(long.agents.length);
 for(const {brief} of long.agents){
  if(brief.length>110000) problems.push('oversize');
  if(brief.includes(form)) problems.push('private file');
  const match=/Review evidence file: (.+)/.exec(brief);
  if(!match){problems.push('no separate evidence');continue;}
  const evidence=fs.readFileSync(match[1],'utf8');
  assert(evidence.includes(out.observations.use.result));
  assert(!evidence.includes('private fixture value 947')&&!evidence.includes('different private wording'));
 }
}
assert.deepEqual(problems,[]);
fs.writeFileSync(form,'{');
const broken=await review();
assert(broken.summary.includes(form),broken.summary);
""")

    def test_the_diff_and_the_principles_come_with_the_brief(self):
        self.journey(r"""
const start='=== The diff.', left='Generated files in this change, not part of the text at the end. You can still read them: record.jsonl';
const only=async()=>{ fs.rmSync(recordDir(7),{recursive:true,force:true}); return (await review()).agents[0].brief; };
// Main says which files are generated. The branch and the folder do not have it.
data.base=commit('main-marks',base,{'.gitattributes':'record.jsonl linguist-generated\n'}); git('switch','-q','price');
data[7]=pin(commit('with-record',head,{'record.jsonl':'a long record\n'}));
const brief=await only();
assert(brief.includes('who pays for a false alarm and for a miss'));
assert(brief.includes('Challenge a copied number'));
assert(brief.includes('If the evidence supports no cutoff'));
assert(brief.includes(principlesText)); assert(brief.includes('(its text is at the end)'));
assert(brief.slice(brief.indexOf(start)).includes("price.py")); assert(!brief.includes('a long record')); assert(brief.includes(left));
// The whole comes near T3's limit for a message: the reviewer reads the diff itself.
for(const words of [21000,30000]){
 data[7]=pin(commit('long-'+words,head,{'record.jsonl':'a long record\n','long.txt':'word '.repeat(words)}));
 const big=await only();
 assert(big.length<110000,String(big.length)); assert(!big.includes(start)); assert(big.includes(left)); assert(big.includes(principlesText)); assert(big.includes('The diff: git -C '));
}
data[7]=pin(commit('old-letters',head,{'old.txt':Buffer.from([0x93,0x61,0x94,10])}));
const old=await only();
assert(!old.includes(start)); assert(old.includes(principlesText)); assert(old.includes('The diff: git -C '));
""")

    def test_an_old_serious_fault_merges_and_the_coordinator_is_told(self):
        self.journey(r"""
fs.rmSync(file('decision'),{force:true});
const old='Saving loses the last value.', fresh='It charges twice.', list=()=>cli('settle','7');
says=name=>({findings:name===first.name?[note({breaks:old,serious:true,already:true}),note({breaks:fresh,serious:true})]:[]});
const seen=await review();
assert.match(seen.sends.at(-1).body,/: 1 findings to answer, 1 that stop nothing\./);
assert(seen.agents.every(({brief})=>brief.includes('or if the fault was there before this change and either the owner would notice it in normal use or an approved line promises to repair it')));
assert(seen.agents.every(({brief})=>brief.includes('check with git -C '+JSON.stringify(projectPath)+' show '+base+':<path>')),'the brief names the version before the change');
assert.match(list(),new RegExp('1-'+first.name+'-1 \\| no mark needed \\| serious, already so before \\| .*'+old));
await reject('',new RegExp('#7: 1-'+first.name+'-2 is not marked\\. '),[7],'',{change:null});
assert.match(cli('settle','7','1-'+first.name+'-2','declined','price.py:1 charges once.'),/is complete/);
const merged=await land('',[7],'',{change:null});
assert.equal(merged.outcome,'merged',JSON.stringify(merged));
const [toCoordinator,toMain]=merged.sends.map(s=>s.body);
assert(toCoordinator.endsWith('Faults from before this change. Give each one to somebody to repair:\n#7 (serious, already so before): '+old),toCoordinator);
assert(toMain.includes(fresh)&&!toMain.includes(old),'the owner reads only what this change did');
assert(!fs.existsSync(file('decision')),'no owner card');
// Marking it by hand gives no advice to ask the owner, and the declined one is no fault of this change.
const said=cli('settle','7','1-'+first.name+'-1','follow-up','The report owner takes it.');
assert(!said.includes('--owner'),said);
""")

    def test_the_lead_and_reviewers_can_follow_the_same_failure(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
assert.match(cli('brief'),/1\. Keep spaces exactly\.\n2\. Include the second file\.\nReviewers refer to these promises in order as line-1, line-2\.\nExclusions\nexclusion-1: No renames\./);
const id='1-'+first.name+'-2', next='2-'+first.name+'-1';
const observed='Saving two spaces failed. Reopening with one and two now preserves both.';
const rows=R.lineKeys(record,principlesText).map(key=>({key,checked:key==='principle-1'?'Traced the save button.':'Unrelated check.'}));
says=name=>name===first.name?{rows,findings:[note({key:'none',breaks:'An older suggestion.'}),note({serious:true})]}:{};
await review();
const before=cli('settle','7');
assert(before.indexOf(id+' | NOT MARKED')<before.indexOf('An older suggestion.'),before);
assert.match(before,/Traced the save button\./);
assert(!before.includes('Unrelated check.'));
cli('settle','7',id,'fixed',observed);
data[7]=pin(commit('save',head,{'price.py':"print('a  b')\n"}));
says=()=>({rows:[{key:id,checked:'Traced autosave too.'}],findings:[note({key:id,breaks:'Autosave loses spaces.',serious:true})]});
const failed=await review();
assert.equal(failed.agents.length,1);
assert(failed.agents[0].brief.includes(observed));
const list=cli('settle','7');
assert(list.includes(next+' | NOT MARKED') && list.includes('Traced autosave too.'),list);
const report=list.slice(list.indexOf(id+' | fixed'),list.indexOf('An older suggestion.'));
for(const text of ['It loses a space.',observed,'Traced the save button.']) assert(report.includes(text),list);
assert(list.indexOf(next+' |')<list.indexOf(id+' | fixed'),list);
const proof='Autosave and the button kept both spaces.';
cli('settle','7',next,'fixed',proof);
data[7]=pin(commit('autosave',data[7].head.sha,{'price.py':"print('a  b  c')\n"}));
let reads=0;
says=()=>({rows:[id,next].map(key=>({key,checked:'Read '+(++reads)+' for '+key}))});
const last=await review();
assert.equal(last.agents.length,3);
for(const {brief} of last.agents) assert(brief.includes(proof),brief);
const complete=cli('settle','7');
assert.match(complete,/is complete/);
assert(complete.includes('Repair checks in round 3') && complete.includes('Repair checks in round 4'),complete);
for(let i=1;i<=6;i++) assert.equal(complete.split('Read '+i+' for ').length,2,complete);
""")

    def test_what_was_answered_is_told_to_every_reviewer_of_the_next_round(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const told='Already answered on this change', id='1-'+first.name+'-1', left='1-'+first.name+'-2', fixed='1-'+first.name+'-3';
says=name=>name===first.name?{findings:[note({serious:true}),note({breaks:'The name is odd.'}),note({breaks:'It is slow.',serious:true})]}:{};
const one=await review();
assert(one.agents.length>1&&one.agents.every(({brief})=>!brief.includes(told)),'nothing is answered in the first round');
cli('settle','7',id,'declined','price.py:1 keeps the space.'); cli('settle','7',left,'follow-up','Rename it later.'); cli('settle','7',fixed,'fixed');
data[7]=pin(commit('price-again',head,{'price.py':"print('a  b')\n"}));
says=()=>({});
const two=await review();
// The one who raised the fixed fault looks first, then all read again.
assert.equal(two.agents.filter(({name})=>name.endsWith('-full')).length,one.agents.length);
for(const {brief} of two.agents){
 const part=brief.slice(brief.indexOf(told),brief.indexOf('This change was reviewed before.'));
 assert(part.includes(id+': price.py:1 It loses a space. Answer: declined, price.py:1 keeps the space.'),brief);
 assert(part.includes(left+': price.py:1 The name is odd. Answer: follow-up, Rename it later.'),brief);
 assert(!part.includes(fixed),'a repair is read again, not answered');
}
// No reviewer gave a row for an answered finding, and nobody has to answer it again.
assert.match(two.sends[0].body,/: 0 findings to answer, 0 that stop nothing/);
assert.match(cli('settle','7'),/is complete/);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_a_reviewer_keeps_hearing_the_answer_to_its_own_doubt(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const why='It misses line 2.', answer='Line 2 is in price.py:1.', next=(name,text)=>{data[7]=pin(commit(name,data[7].head.sha,{'price.py':text}));};
says=name=>name===first.name?{fits:false,fitsReason:why}:{};
await review();
cli('settle','7',doubt(first),'wrong',answer,'price.py:1');
next('price-two',"print('a  b')\n"); says=()=>({});
const hears=seen=>seen.agents.filter(({name})=>name==='review-'+first.name).map(({brief})=>brief);
const two=hears(await review());
assert(two.length===1&&two[0].includes('The lead marked that declined ('+answer),two[0]);
assert(!two[0].includes(doubt(first)+': '),'told once');
// It now says that the work fits. In the third round it still knows.
next('price-three',"print('a   b')\n");
const three=hears(await review());
assert(three.length===1&&three[0].includes(doubt(first)+': ')&&three[0].includes('Answer: declined, '+answer),three[0]);
// Another doubt of the same reviewer does not hide the answer to its first one.
const reason='The second file was asked for.';
next('price-four',"print('a    b')\n"); says=name=>name===first.name?{fits:false,fitsReason:'It adds a file.'}:{};
await review();
cli('settle','7','4-'+first.name+'-fits','wrong',reason,'price.py:1');
next('price-five',"print('a     b')\n"); says=()=>({});
const five=hears(await review());
assert(five.length===1&&five[0].includes('The lead marked that declined ('+reason),five[0]);
assert(five[0].includes(doubt(first)+': ')&&five[0].includes('Answer: declined, '+answer),five[0]);
""")

    def test_on_personal_work_a_reviewer_hears_the_answer_to_its_own_misfit(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=name=>name===first.name?{fits:false,fitsReason:'It misses line 2.'}:{};
const round=async n=>{ flush(); return (await going('review',{project:'p',projectPath,repo,pr:7,change_id:'personal-'+n},'personal-'+n)).calls; };
assert((await round(1)).length>1);
const id='1-'+first.name+'-1';
addEntry(repo,7,()=>({type:'mark',id,mark:mark('declined',{reason:'Line 2 is in price.py:1.'})}));
data[7]=pin(commit('price-two',data[7].head.sha,{'price.py':"print('a  b')\n"})); says=()=>({});
const {brief}=(await round(2)).find(({name})=>name==='review-'+first.name).opts;
assert(brief.includes(id+': ')&&brief.includes('Answer: declined, Line 2 is in price.py:1.'),brief);
""", repo="cartwmic/scratch")

    def test_a_declined_complaint_merges_and_the_coordinator_is_told_once(self):
        self.journey(r"""
data[7].title='Keep the spaces';
const result=await land('',[7],'',{change:r=>{
 const both=R.addReview(marked('declined')(r),1,
  {...r.rounds[0].reviewers[0]},[note({breaks:'The name is odd.'})]);
 return R.addMark(both,'1-'+first.name+'-2',mark('follow-up',{reason:'Rename it later.'}));
}});
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert.equal(result.sends.length,1,JSON.stringify(result.sends));
assert.equal(result.sends[0].thread,'coord-thread');
assert.match(result.sends[0].body,/^Merged Keep the spaces https:\/\/github\.com\/.*\/pull\/7\./);
assert.match(result.sends[0].body,/left as they are:\n#7: It loses a space\. \(It is meant to\.\)/);
assert.match(result.sends[0].body,/follow-up:\n#7: The name is odd\. \(Rename it later\.\)/);
// Serious declines come first across the batch, whichever PR and order they were found in.
const batch=await land('',[7,8],'',{change:r=>r.pr===7?marked('declined')(r):marked('declined',{reason:'Nobody reads it.'},{serious:true,breaks:'It can lose a price.'})(r)});
assert.equal(batch.outcome,'merged',JSON.stringify(batch));
assert.match(batch.sends[0].body,/left as they are:\n#8 \(serious\): It can lose a price\. \(Nobody reads it\.\)\n#7: It loses a space\./);
const risks=batch.trace.filter(r=>r.action==='serious-declined');
same(risks.map(({ts,duration_ms,...row})=>row),[{change_id:risks[0].change_id,action:'serious-declined',stage:'after-merge',outcome:'declined',run:risks[0].run,repo,prs:[7,8],
 pr:8,head:member,reviewer:first.name,finding:'1-'+first.name+'-1',text:'It can lose a price.',reason:'Nobody reads it.'}]);
// Main hears only of the serious one.
same(batch.sends.map(s=>s.thread),['coord-thread',mainThread]);
assert.match(batch.sends[1].body,/^Merged Keep the spaces .*\/pull\/7, Price .*\/pull\/8\.\nFindings left as they are:\n#8 \(serious\): It can lose a price\. \(Nobody reads it\.\)$/);
// The thread that started the run gets neither.
same((await land('',[7],'',{notifyThreadId:'lead-thread'})).sends.map(s=>s.thread),['coord-thread']);
const later=await land('',[7],'',{change:marked('follow-up',{card:'risk'},{serious:true})});
assert.equal(later.outcome,'refused'); assert(!later.trace.some(r=>r.action==='serious-declined'),'only a merge logs it');
setSendMode('fail');
const quiet=await land();
assert.equal(quiet.outcome,'merged','a message that does not arrive undoes nothing');
assert(quiet.trace.some(r=>r.step==='tell-coordinator'&&r.outcome==='refused'));
// One send that fails does not stop the other.
for(const [thread,step] of [['coord-thread','tell-coordinator'],[mainThread,'tell-main-serious']]){
 setSendMode('not '+thread);
 const half=await land('',[7],'',{change:marked('declined',{},{serious:true})});
 same(half.sends.map(s=>s.thread),['coord-thread',mainThread]);
 same(half.trace.filter(r=>/^tell-/.test(r.step)&&r.outcome==='refused').map(r=>r.step),[step]);
}
""")

    def test_approved_work_merges_without_a_second_question(self):
        self.journey(r"""
const noCard=()=>assert(!fs.existsSync(file('decision')),'the owner is asked: '+(fs.existsSync(file('decision'))&&fs.readFileSync(file('decision'),'utf8')));
fs.rmSync(file('decision'),{force:true});
// One reviewer's doubt. The record holds only the reviewer's answer, as one from before the finding existed.
const open=await reject('',/not complete/,[7],'',{change:doubted([first])}); noCard();
assert.equal(open.summary,'The review is not complete. #7: '+openDoubt(doubt(first),first.name+' misses line 2.')+'. See change settle <pr>, or run change review <pr>.');
const declined=await land('',[7],'',{change:doubted([first,'declined'])}); noCard();
assert.equal(declined.outcome,'merged',JSON.stringify(declined));
same(declined.sends.map(s=>s.thread),['coord-thread',mainThread]);
assert(declined.sends[1].body.endsWith('\nFindings left as they are:\n#7 (serious): '+first.name+' misses line 2. (It is meant to.)'),declined.sends[1].body);
// The work computer.
const approve=(name,exceptions)=>{
 const intent={...record,exceptions,card:name,lines:['1. Buy a disk.','2. Erase the old disk.'],
   approve:'Prepare only. Ask separately before paying.'};
 intent.sha256=hashIntent(intent); decision(name,question(intent),'approve','approve');
 fs.writeFileSync(path.join(dir,'intents',intent.sha256+'.json'),JSON.stringify(intent));
 data[7]={...pin(head),body:pin(head).body.replace(record.sha256,intent.sha256)};
};
approve('work',['work-machine']);
const work=await land(); noCard();
assert.equal(work.outcome,'merged',JSON.stringify(work));
approve('prot',['protected-paths']);
const prot=await land(); noCard();
assert.equal(prot.outcome,'merged',JSON.stringify(prot));
for(const actions of ['spend','one-way-door','spend, one-way-door']){
 approve('reserved-'+actions,['work-machine','protected-paths',...actions.split(', ')]);
 await reject('',/Await owner decision reserved/);
 const card=JSON.parse(fs.readFileSync(file('decision')));
 assert.equal(card.decision,'Allow '+actions+' for this change?');
 same(card.choices,[{value:'approve',description:'Allow '+actions+' and continue'},
                    {value:'reject',description:'Block '+actions+' and hold this change'}]);
 assert(!card.readerText);
}
""")

    def test_two_reviewers_who_doubt_ask_the_owner_once(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const asked=()=>JSON.parse(fs.readFileSync(file('decision')));
const settle=(kind,...ids)=>{ for(const id of ids) cli('settle','7',id,...(kind==='fixed'?['fixed','Restored line 2.']:['wrong','Line 2 is in.','price.py:1'])); };
const push=name=>{ git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD')); };
const change=text=>{ git('switch','-q','price'); fs.writeFileSync(file('price.py'),text); git('commit','-qam',text); push(); };
const merges=async()=>{ fs.rmSync(file('decision'),{force:true}); const got=await land('',[7],'',{change:null}); assert.equal(got.outcome,'merged',JSON.stringify(got)); return got; };
const unfit=why=>({fits:false,fitsReason:why});
const told=(run,seat)=>/Last time you said it does not fit.*/.exec(run.agents.find(c=>c.name==='review-'+seat.name).brief)?.[0];
says=name=>unfit(name===first.name?'It drops line 2.':'It adds a page.');
await review();
assert.match(cli('settle','7'),new RegExp(doubt(first)+' \\| NOT MARKED \\| serious \\| fits \\| It drops line 2'));
settle('declined',doubt(first)); cli('settle','7',doubt(second),'wrong','The page was asked for.','price.py:1');
await reject('',/reviewers said it does not fit what the owner approved\. Await owner decision fits,/,[7],'',{change:null});
const ask=asked();
checkQuestion(record.story.what,'It drops line 2.', 'It adds a page.');
assert.equal(ask.recommendation,'The lead would merge it. The reason: Line 2 is in. The page was asked for.');
assert.match(ask.decision,new RegExp('Reviewer '+first.name+' says: It drops line 2\\. Reviewer '+second.name+' says: It adds a page\\.'));
// The card may have another wording, but the owner has to have read each open doubt on it.
decision('fits',{...ask,decision:'2 reviewers have said it does not fit. '+first.name+': It drops line 2.'},'approve','yes');
await reject('',/Owner decision fits does not match this request/,[7],'',{change:null});
decision('fits',{...ask,decision:'2 reviewers have said it does not fit. '+second.name+': It adds a page. '+first.name+': It drops line 2.'},'approve','yes');
await merges();
// The yes holds after main is merged in, and after one of the doubts is fixed.
data.base=commit('main-moved',base,{unrelated:'from main\n'});
git('switch','-q','price'); git('merge','-q','--no-edit',data.base); push();
assert.equal((await review()).agents.length,0);
await merges(); assert(!fs.existsSync(file('decision')));
assert.equal(ask.key,R.fitsQuestion(readRecord(repo,7)).key);
assert.match(ask.background,/PR #7 .*reviewers/);
settle('fixed',doubt(first));
change("print('a  b')\n");
says=name=>name===second.name?unfit('It adds two pages.'):{};
const again=await review();
assert.doesNotMatch(told(again,first),/Say it again/);
assert.equal(told(again,second),'Last time you said it does not fit: It adds a page. The owner approved it all the same. Say it again only if this diff adds a new misfit.');
// A new doubt does ask again.
const newer='3-'+second.name+'-fits';
await reject('',new RegExp('settle 7 '+newer),[7],'',{change:null});
settle('declined',newer);
await reject('',/Await owner decision fits-2,/,[7],'',{change:null});
assert.notEqual(asked().key,ask.key); assert.match(asked().decision,/It adds two pages\./);
// It says the same after the lead's reason, and the owner says no. The next review tells it so.
says=name=>name===second.name?unfit('It adds two pages.'):{};
change("print('a   b')\n");
assert.match(told(await review(),second),/It adds two pages\. The lead marked that declined \(Line 2 is in\.\)\. Say it again only if that is wrong or/);
settle('declined','4-'+second.name+'-fits');
await reject('',/Await owner decision fits-3,/,[7],'',{change:null});
decision('fits-3',asked(),'reject','no','Leave the pages out.',{answer:{answeredAt:'2026-12-19T00:05:00Z'}});
await reject('',/An answered owner card for this exact request is required/,[7],'',{change:null});
// Every review tells it of the no until it takes the doubt back, whether the lead marks the doubt fixed or declined.
const no='Last time you said it does not fit: It adds two pages. The owner said no to the merge (Leave the pages out.). Say it again unless this diff settles it.';
settle('fixed','4-'+second.name+'-fits');
change("print('a    b')\n");
assert.equal(told(await review(),second),no);
settle('declined','5-'+second.name+'-fits');
says=()=>({});
change("print('a     b')\n");
assert.equal(told(await review(),second),no);
const last=await merges(); assert(!fs.existsSync(file('decision')));
// Both took their doubts back: Main hears nothing, and the Coordinator only how many the lead had declined.
same(last.sends.map(s=>s.thread),['coord-thread']); assert.match(last.sends[0].body,/pull\/7\.\n#7: 3 solved doubts about the fit left out\. Read with: change settle 7$/);
""")

    def test_saved_dismissal_needs_the_original_reviewers_confirmation(self):
        self.cut_journey(r"""
reviewed(7,doubted([first]));
const fit=doubt(first);
const legacy=who=>addEntry(repo,7,()=>({type:'mark',id:who,mark:mark('declined')}));
legacy(fit);
await reject('',/change settle 7 .*wrong/,[7],'',{change:null});
assert.match(cli('settle','7'),/change settle 7 .*wrong/);
cli('settle','7',fit,'wrong','Risk approved','owner decision');
assert.equal(readRecord(repo,7).marks[fit].confirmation.agreed,true);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
reviewed(7,withFinding());
addEntry(repo,7,()=>({type:'round',head,fork:base,intent:record.sha256,run:'again'}));
for(const seat of [first,second]) addEntry(repo,7,()=>({type:'answer',round:2,reviewer:answerOf(seat),findings:[note({key:id})]}));
for(const seat of [first,second]) legacy('2-'+seat.name+'-1');
for(const seat of [first,second]) {
 const who='2-'+seat.name+'-1';
 await reject('',new RegExp('change settle 7 '+who+' wrong'),[7],'',{change:null});
 cli('settle','7',who,'wrong','Risk approved','owner decision');
}
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_failed_save_and_expanded_objection(self):
        self.cut_journey(r"""
const fit=doubt(first), wrong=proof=>cli('settle','7',fit,'wrong','Check the reference',proof);
reviewed(7,doubted([first]));
const gap=path.join(recordDir(7),'999.json');
fs.writeFileSync(path.join(bin,'gap'),gap);
assert.throws(()=>wrong('save failure'),/cannot be read/);
fs.unlinkSync(gap);
assert(!readRecord(repo,7).marks[fit]);
await reject('',/does not fit/,[7],'',{change:null});
assert.match(wrong('no proof'),/disagreed/);
addEntry(repo,7,()=>({type:'answer',round:1,reviewer:answerOf(first,{fits:false,fitsReason:'Another gap.'}),findings:[]}));
assert.throws(()=>wrong('price.py:1'),/disagreed/);
const retry=log().findLast(row=>row.action==='change-settle');
same([retry.outcome,retry.repo,retry.pr,retry.finding,retry.reviewer],['refused',repo,7,fit,first.name]);
assert.match(cli('settle','7'),/reviewer disagreed.*Check the reference/i);
await reject('',/disagreed/,[7],'',{change:null});
cli('settle','7',fit,'fixed','Repaired both gaps');
assert.match(cli('settle','7'),/change review 7/);
""")

    def test_only_the_raising_reviewer_can_accept_the_evidence(self):
        self.cut_journey(r"""
const reads=()=>fs.readFileSync(path.join(bin,'checks'),'utf8').trim().split('\n').map(JSON.parse);
const wrong=(who,why,proof)=>cli('settle','7',who,'wrong',why,proof);
const fit=doubt(first);
reviewed(7,doubted([first]));
assert.throws(()=>wrong(fit,'Unavailable','offline'),/cut.*--owner/);
assert.equal(readRecord(repo,7).marks[fit],undefined);
assert.equal(reads().length,1);
flush();
cut(fit,'proof','Keep the disputed behavior');
const request=questionAsked();
decision('risk',request,'approve','yes');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
assert.equal(reads().length,1);
fs.rmSync(file('decision'));
reviewed(7,doubted([first]));
wrong(fit,'Risk approved','owner decision');
const [args,requestData]=reads()[1];
assert(args.includes(first.model));
assert.equal(requestData.finding.id,fit);
assert.equal(requestData.proof,'owner decision');
assert.equal(requestData.reason,'Risk approved');
assert.equal(requestData.reviewer,first.name);
const accepted=readRecord(repo,7).marks[fit];
assert.equal(accepted.confirmation.agreed,true);
for(const patch of [{model:'different'},{reviewer:second.name}]){
 const changed={...accepted,confirmation:{...accepted.confirmation,...patch}};
 addEntry(repo,7,()=>({type:'mark',id:fit,mark:changed}));
 await reject('',/original reviewer/,[7],'',{change:null});
}
addEntry(repo,7,()=>({type:'mark',id:fit,mark:accepted}));
assert(!fs.existsSync(file('decision')));
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
reviewed(7,withFinding());
addEntry(repo,7,()=>({type:'round',head,fork:base,intent:record.sha256,run:'next'}));
for(const seat of [first,second]) addEntry(repo,7,()=>({type:'answer',round:2,reviewer:answerOf(seat),findings:[note({key:id})]}));
const one='2-'+first.name+'-1',two='2-'+second.name+'-1';
await reject('',/is not marked/,[7],'',{change:null});
assert.throws(()=>cli('settle','7',one,'follow-up','Later'),/Use fixed/);
cli('settle','7',id,'declined','Original advice');
fs.writeFileSync(path.join(bin,'compete.cjs'),`
const {landIo}=require(${JSON.stringify(path.join(installed,'workflow_clients/land-io.ts'))});
landIo({repo:${JSON.stringify(repo)},projectPath:process.cwd()}).take(7,'competing-review').then(
 ()=>{},error=>{require('node:assert').match(error.message,/locked/); require('node:fs').writeFileSync(__filename+'.blocked','yes');});
`);
assert.match(wrong(one,'Lead ordered it','agent order'),/disagreed/);
assert(fs.existsSync(path.join(bin,'compete.cjs.blocked')));
assert.equal(reads()[2][1].proof,'agent order');
assert.equal(reads()[2][1].reason,'Lead ordered it');
assert.equal(reads()[2][1].finding.id,one);
assert(reads()[2][0].includes(first.model));
assert.equal(readRecord(repo,7).marks[one].confirmation.agreed,false);
await reject('',/disagreed/,[7],'',{change:null});
assert.throws(()=>wrong(one,'Risk approved','owner decision'),/disagreed/);
cli('settle','7',one,'fixed','Repair');
assert.throws(()=>wrong(one,'Risk approved','owner decision'),/disagreed/);
assert.equal(reads().length,3);
cut(one);
wrong(two,'Risk approved','owner decision');
assert(reads()[3][0].includes(second.model));
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
reviewed(7,withFinding());
addEntry(repo,7,()=>({type:'round',head,fork:base,intent:record.sha256,run:'minor'}));
for(const seat of [first,second]) addEntry(repo,7,()=>({type:'answer',round:2,reviewer:answerOf(seat),findings:[note({key:id})]}));
assert.throws(()=>wrong(two,'Unavailable','offline'),/cut.*--owner/);
assert.match(cli('settle','7'),/--owner/);
cut(two,'small','Keep minor change','--owner');
assert.equal(questionAsked().key,R.markQuestion(readRecord(repo,7),two,readRecord(repo,7).marks[two]).key);
assert(readRecord(repo,7).marks[two].card);
""")

    def test_what_closes_a_doubt_without_the_question(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=name=>({fits:false,fitsReason:name+' misses line 2.'});
await review();
for(const seat of [first,second]) cli('settle','7',doubt(seat),'fixed','Restored line 2.');
await reject('',new RegExp(doubt(first)+' is marked fixed but not rechecked; '+doubt(second)+' is marked'),[7],'',{change:null});
says=()=>({});
fs.rmSync(file('decision'),{force:true});
await review();
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
assert(!fs.existsSync(file('decision')),'both are fixed');
// The same for one reviewer's doubt.
reviewed(7,doubted([first]));
cli('settle','7',doubt(first),'fixed','Restored line 2.');
await review();
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
assert(!fs.existsSync(file('decision')),'the only doubt is fixed');
// The lead sent both to the owner itself, so there is no second question about them.
const own=r=>[first,second].reduce((all,seat)=>R.addMark(all,doubt(seat),mark('declined',{card:'own-'+seat.name})),doubted([first],[second])(r));
reviewed(7,own);
for(const seat of [first,second]) decision('own-'+seat.name,R.markQuestion(readRecord(repo,7),doubt(seat),mark('declined')),'approve','yes');
assert.equal((await land('',[7],'',{change:own})).outcome,'merged');
assert(!fs.existsSync(file('decision')),'the owner answered both already');
""")
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const result=await land('',[7],'',{change:doubted([first,'declined'],[second,'declined'])});
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert(!fs.existsSync(file('decision')),'the lead approves personal work');
""", repo='cartwmic/scratch')

    def test_one_try_asks_for_every_card_a_pr_needs(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
const {reservedQuestion}=core('intent');
const answer=(card,ask,choice)=>{ sql("DELETE FROM transcript WHERE event->>'$.id'='"+card+"'"); if(choice) decision(card,ask,choice,choice); };
const reserved={...record,lines:['1. Buy a disk for $12.','2. Include the second file.'],approve:'Order the disk today.',exceptions:['spend'],card:'spend'};
reserved.sha256=hashIntent(reserved); decision('spend',question(reserved),'approve','approve');
fs.writeFileSync(path.join(dir,'intents',reserved.sha256+'.json'),JSON.stringify(reserved));
data[7].body=data[7].body.replace(record.sha256,reserved.sha256);
const target=repo+'#7@'+head, id='1-'+first.name+'-1', wait=card=>'Await owner decision '+card+', then retry land';
decision('right',{key:'land-override:'+target,decision:'Override review for '+target+'?',choices:['override','hold']},'override','please override','incident');
const first7='#7: '+wait('reserved')+'.', no='An answered owner card for this exact request is required';
const incomplete=(...why)=>'The review is not complete. #7: '+why.join('; ')+'. See change settle <pr>, or run change review <pr>.';
const unfit='reviewers said it does not fit what the owner approved. ';
const both=doubted([first,'declined'],[second,'declined']), ready=r=>both(marked('follow-up',{card:'risk'},{serious:true})(r));
// One serious finding left for later, and two reviewers who say the work does not fit: three cards with the reserved action.
reviewed(7,ready);
const ask=reservedQuestion(reserved,7,head), risk=R.markQuestion(readRecord(repo,7),id,mark('follow-up')), fits=R.fitsQuestion(readRecord(repo,7));
const tried=async(override='')=>{ fs.rmSync(file('decision'),{force:true}); const {outcome,summary}=await land('',[7],override,{change:null}); return outcome==='merged'?outcome:summary; };
const lastAsked=()=>JSON.parse(fs.readFileSync(file('decision'))).key;
assert.equal(await tried(),first7+' '+incomplete(id+': '+wait('risk'),unfit+wait('fits'))); assert.equal(lastAsked(),fits.key);
// Two yeses of three are not enough. An override answers all but the reserved action.
const all={reserved:ask,risk,fits};
for(const open of Object.keys(all)){
 for(const card of Object.keys(all)) answer(card,all[card],card===open?null:'approve');
 for(const override of ['','right']){
  const said=await tried(override);
  if(override&&open!=='reserved') assert.equal(said,'merged'); else assert.match(said,new RegExp('^((?!Await).)*'+wait(open)+'((?!Await).)*$'));
 }
}
// After a "no" nothing more is asked.
for(const card of Object.keys(all)) answer(card);
answer('reserved',ask,'reject'); assert.equal(await tried(),no); assert(!fs.existsSync(file('decision')));
answer('reserved'); answer('risk',risk,'reject');
assert.equal(await tried(),first7+' '+incomplete(id+': '+no)); assert.equal(lastAsked(),ask.key);
// Nor while the review itself is not done.
answer('risk',risk,'approve');
for(const [change,why] of [[r=>both(withFinding({serious:true})(r)),/is not marked/],[r=>both(marked('fixed',{},{serious:true})(r)),/not rechecked/],
 [r=>{ const x=both(r); return {...x,rounds:x.rounds.map(at=>({...at,reviewers:[{...at.reviewers[0],skipped:['line-1']}]}))}; },/has not finished/]]){
 reviewed(7,change); assert.match(await tried(),why); assert.equal(lastAsked(),ask.key);
}
reviewed(7,ready);
for(const card of Object.keys(all)) answer(card,all[card],'approve');
// The check just before the merge says the same.
const run=await stopAt('full-ci','land',[7]);
for(const card of Object.keys(all)) answer(card);
const {result}=await run.answer();
assert.equal(result.summary,first7+' '+incomplete(id+': '+wait('risk'),unfit+wait('fits'))); assert(!calls().some(c=>c[1]==='merge'));
for(const card of Object.keys(all)) answer(card,all[card],'approve');
assert.equal(await tried(),'merged');
""")

    def test_plane_follows_the_merge_and_cannot_stop_it(self):
        self.journey(r"""
assert.equal((await land()).outcome,'merged');
const [comment,move]=plane();
assert.match(comment.at(-1),/^Merged https:.*\/pull\/7 as [0-9a-f]{40}\. Nothing remains in this change\. The item stays open\.$/);
assert.deepEqual(move.slice(0,6),['transition','AGENT-467','--state','In Progress','--group','started']);
data[8].body+='\nRemaining: the second half';
assert.equal((await land('',[7,8])).outcome,'merged');
assert.equal(plane().length,2,'one item gets one comment for the whole batch');
assert.match(plane()[0].at(-1),/pull\/7, .*pull\/8 as .* Remaining: the second half\. The item stays open\.$/);
assert.equal(plane()[1][3],'In Progress');
const down=await land('plane-down');
assert.equal(down.outcome,'merged',JSON.stringify(down));
assert(down.trace.some(r=>r.stage==='after-merge'&&r.outcome==='refused'&&/comment failed/.test(r.reason)));
""")

    REPAIRS = r"""
const reviewLog=path.join(tmpRoot,'traces'); process.env.AGENT_TRACES_DIR=reviewLog;
const at=item=>path.join(reviewLog,'emitted/review',item,'findings.jsonl');
const escapes=item=>fs.existsSync(at(item))?fs.readFileSync(at(item),'utf8').trim().split('\n').map(JSON.parse):[];
const repair=(pr,line,title='Price',branch='price')=>{ data[pr]=pin(data[pr].head.sha); data[pr].title=title; data[pr].head.ref=branch; if(line) data[pr].body+='\r\n'+line+'\r\nRemaining: more'; };
const told=out=>{ assert.equal(out.outcome,'merged',JSON.stringify(out)); same(out.trace.filter(r=>r.step==='caused-by').map(r=>[r.outcome,r.reason]),[['ok',undefined]]);
 return out.trace.filter(r=>r.action==='caused-by').map(({pr,stage,outcome,cause,named})=>({pr,stage,outcome,cause,named})); };
const row=(pr,outcome,more={})=>({pr,stage:'after-merge',outcome,cause:undefined,named:undefined,...more});
"""

    def test_a_repair_that_names_its_cause_is_one_escape_in_the_review_log(self):
        self.journey(self.REPAIRS + r"""
assert.match(cli('brief'),/repairs a fault, put one line in the PR body: 'Caused by: #<number>, <what went wrong>\. Serious: yes\|no\. A reviewer had named it: yes\|no'.*OWNER\/REPO#N.*'Caused by: not a recent change'/);
// The change that brought it in was reviewed here twice, so its last round and head are known.
for(const sha of ['a','b']) addEntry(repo,5,()=>({type:'round',head:sha.repeat(40),fork:base,intent:'x',run:'r'}));
repair(7,'Caused by: #5, prices lost their spaces. A reviewer had named it: yes');
same(told(await land()),[row(7,'fault',{cause:repo+'#5',named:true})]);
const [{at:when,...one},...others]=escapes('dotfiles#5'); same(others,[]); assert.match(when,/^\d{4}-\d\d-\d\dT[\d:]{8}Z$/);
same(one,{event:'escape',item:'dotfiles#5',head:'b'.repeat(40),round:2,found_by:repo+'#7',text:'prices lost their spaces. A reviewer had named it: yes'});
// Landed again, and with another repair of the same change and one of another repository, in one batch.
repair(8,'Caused by: #5, the total was wrong. A reviewer had named it: no');
same(told(await land('',[7,8])),[row(7,'fault',{cause:repo+'#5',named:true}),row(8,'fault',{cause:repo+'#5',named:false})]);
same(escapes('dotfiles#5').map(e=>e.found_by),[repo+'#7',repo+'#8']);
repair(7,'caused by: some-owner/other.repo#12, it never started');
same(told(await land()),[row(7,'fault',{cause:'some-owner/other.repo#12'})]);
same(escapes('other.repo#12').map(({at,...e})=>e),[{event:'escape',item:'other.repo#12',found_by:repo+'#7',text:'it never started'}]);
// A log from before, whose last line has no end.
fs.mkdirSync(path.dirname(at('dotfiles#4')),{recursive:true}); fs.writeFileSync(at('dotfiles#4'),JSON.stringify({event:'round',round:3,head:'old'}));
repair(7,'Caused by: #4, it broke. A reviewer had named it: no'); await land();
same(escapes('dotfiles#4').slice(1).map(e=>[e.found_by,e.round,e.head]),[[repo+'#7',3,'old']]);
// T3 stopped after the step ended and before it saved that: nothing is written twice.
repair(7,'Caused by: #3, it broke. A reviewer had named it: no'); reviewed(7);
const run=await stopAt('sent','land'); await resume(run);
const again=await resume({...run,journal:{land:script.journal.land}});
assert.equal(again.outcome,'merged'); assert.equal(again.trace.filter(r=>r.action==='caused-by').length,1); assert.equal(escapes('dotfiles#3').length,1);
""")

    def test_a_repair_without_a_readable_line_merges_and_is_a_gap(self):
        self.journey(self.REPAIRS + r"""
repair(7,'','Price','fix/price'); repair(8,'Caused by: somebody');
same(told(await land('',[7,8])),[row(7,'missing'),row(8,'missing')]);
repair(7,'Caused by: not a recent change','fix: the price'); repair(8,''); // the second is no repair
same(told(await land('',[7,8])),[row(7,'not-recent')]);
assert(!fs.existsSync(reviewLog));
""")

    def test_a_review_log_that_cannot_be_written_stops_nothing(self):
        self.journey(self.REPAIRS + r"""
fs.writeFileSync(reviewLog,'a file where the folder should be');
repair(7,'Caused by: #5, it broke. A reviewer had named it: yes'); data[7].body=data[7].body.split('\r\nRemaining')[0];
const out=await land();
assert.equal(out.outcome,'merged',JSON.stringify(out));
assert(out.trace.some(r=>r.step==='caused-by'&&r.outcome==='refused'));
assert.equal(out.trace.filter(r=>r.action==='caused-by').length,1,'the action log still has the fault');
same(plane().map(r=>r[0]),['comment','transition']); assert.match(out.sends[0].body,/^Merged Price/); assert.equal(out.trace.at(-1).outcome,'merged');
""")

    def test_the_receipt_counts_attempts(self):
        self.journey(r"""
// Started and never ended, as when T3 cancels a run. Another PR's run does not count, a batch with this PR does.
flush();
cli('land','7'); cli('land','8'); reviewed(7); reviewed(8); cli('land'); cli('land','--look');
assert.throws(()=>cli('land','x'));
// The launcher refuses a PR that cannot merge. No run starts, so that is no attempt.
for(const patch of [{state:'closed'},{draft:true}]){
 github(all=>Object.assign(all[7],patch)); fs.rmSync(file('launch'));
 assert.throws(()=>cli('land','7'),/Expected an open same-repo PR to main/); assert(!fs.existsSync(file('launch')));
 flush(); fs.writeFileSync(file('launch'),'');
}
const row=(await land()).trace.at(-1);
assert.deepEqual([row.action,row.stage,row.outcome,row.prs,row.attempts],['land','result','merged',[7],3]);
assert.match(row.merge_sha,/^[a-f0-9]{40}$/);
""")

    def cut_journey(self, code):
        self.journey(r"""
const stateFile=path.join(scratchHome,'.local/share/coordinator-workspace/STATE.md');
fs.mkdirSync(path.dirname(stateFile),{recursive:true});
fs.writeFileSync(stateFile,'SHARED LIST OF QUESTIONS AND CUTS (live): TASK-8;');
const id='1-'+first.name+'-1', other='1-'+second.name+'-1';
const sitting=()=>JSON.parse(cli('settle','7').split('Review answers and sitting: ')[1].split('\n')[0]);
const cut=(who,impact='small',loss='Later',...options)=>cli('settle','7',who,'cut',impact,loss,'Waiting','Accept',...options,'--question','Accept this cut for now?','--approve','Merge now with this cut','--reject','Hold the merge and finish it first','--happened','2026-01-02 Reviewer raised a cut.','--today','Waits for your decision on this cut.');
const entries=()=>JSON.parse(fs.readFileSync(file('shared-list')));
const questionAsked=()=>JSON.parse(fs.readFileSync(file('decision')));
""" + code)

    def test_an_expanded_doubt_still_requires_repair_after_refusal(self):
        self.cut_journey(r"""
reviewed(7,doubted([first]));
await reject('',/fit|marked/,[7],'',{change:null});
cut(doubt(first),'proof','No saved receipt.');
checkQuestion(record.story.what,'No saved receipt.','Waiting');
decision('risk',questionAsked(),'reject','no');
addEntry(repo,7,()=>({type:'answer',round:1,reviewer:answerOf(first,{fits:false,fitsReason:'Another gap.'}),findings:[]}));
assert.throws(()=>cli('settle','7',doubt(first),'wrong','Detail present','price.py:1'),/owner was asked/);
assert.throws(()=>cut(doubt(first),'proof'),/owner said no/);
cli('settle','7',doubt(first),'fixed','Restored');
await reject('',/fixed but not rechecked/,[7],'',{change:null});
""")

    def test_every_cut_of_a_small_repair_goes_to_the_owner(self):
        self.cut_journey(r"""
const {card:_,sha256:__,...rest}=record, small={...rest,small:{reason:'It repairs one of our own tests.',repaired:'Repaired the price test.'}}, sha256=hashIntent(small);
fs.writeFileSync(path.join(dir,'intents',sha256+'.json'),JSON.stringify({...small,sha256,card:''}));
data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+sha256);
reviewed(7,withFinding({key:'line-1'}));
await reject('',/is not marked/,[7],'',{change:null});
fs.rmSync(file('decision'),{force:true});
cut(id);
assert.equal(questionAsked().key,R.markQuestion(readRecord(repo,7),id,readRecord(repo,7).marks[id]).key);
assert.deepEqual(sitting().waiting,[id]);
await reject('',/Await owner decision/,[7],'',{change:null});
""")

    def test_cut_corrections_keep_independent_finding_links(self):
        self.cut_journey(r"""
reviewed(7,r=>R.addReview(withFinding({key:'line-1'})(r),1,answerOf(second),[note({key:'line-2'})]));
await reject("",/is not marked/,[7],"",{change:null});
cut(id); cut(other); cut(other);
const shared=sitting(), linked=entries().some(row=>row.text.includes('/'+other));
cut(id,'noticeable','Less detail');
const split=sitting();
const ask=questionAsked();
decision('risk',ask,'approve','yes');
cli('settle','7',id,'fixed','Tried to restore detail');
fs.writeFileSync(file('risk-id'),'clarify');
cut(id,'proof','Fewer samples');
const updated=questionAsked();
assert.notEqual(updated.key,ask.key);
assert.deepEqual(sitting().waiting,[id]);
assert.throws(()=>cut(id,'proof','Clarified'),/Resolve the earlier/);
event('decision',{id:'clarify',request:updated,result:{key:updated.key,outcome:'withdrawn',choice:''},answer:{withdrawn:{by:'cli',reason:'Clarify'}}});
fs.writeFileSync(file('risk-id'),'replacement');
cut(id,'proof','Clarified');
assert.notEqual(questionAsked().key,updated.key);
await reject('',/Await owner decision replacement/,[7],'',{change:null});
assert(linked);
assert.equal(shared.listed.length,1);
assert.deepEqual(shared.duplicates,[]);
assert.deepEqual(split.lost,[]);
assert.equal(split.listed.length,2);
assert.deepEqual(sitting().lost,[]);
assert.equal(sitting().listed.length,2);
cli('settle','7',other,'fixed','Repaired');
cut(other,'small','Still delayed');
assert.match(entries().at(-1).text,/Replaces comment: 2/);
sql("DELETE FROM transcript WHERE event->>'$.id' IN ('risk','clarify')");
reviewed(7,withFinding({key:'line-1'}));
fs.writeFileSync(file('shared-list'),'[]');
cli('settle','7',id,'wrong','It covers the line','price.py:1');
assert(sitting().checkDelay);
fs.writeFileSync(file('shared-list'),JSON.stringify([{id:'manual',text:'https://github.com/'+repo+'/pull/7\nClass: small\nLoss: delayed example'}]));
assert(sitting().checkDelay);
""")

    def test_approved_cut_survives_delivery_and_a_failed_list_write(self):
        self.cut_journey(r"""
reviewed(7,withFinding({key:'line-1'}));
await reject('',/is not marked/,[7],'',{change:null});
assert.throws(()=>cli('settle','7',id,'declined','Later'),/evidence/);
const delay=impact=>cut(id,impact,'Formatting later');
assert.deepEqual(sitting().missing,[id]);
fs.writeFileSync(file('lose-confirmation'),'');
assert.throws(()=>delay('small'));
assert.equal(readRecord(repo,7).marks[id].cut.comment,'pending');
assert.match(JSON.parse(fs.readFileSync(file('shared-list')))[0].text.split('\n')[0],/^Review cut /);
delay('small'); delay('small');
assert.equal(entries().length,1);
assert.match(entries()[0].text,/Formatting later/);
assert(sitting().checkDelay);
const row=entries()[0];
const setList=rows=>fs.writeFileSync(file('shared-list'),JSON.stringify(rows));
setList([]);
assert.deepEqual(sitting().lost,[id]);
setList([row,{...row,id:'dup'}]);
assert.deepEqual(sitting().duplicates,[[row.id,'dup']]);
setList([row,{id:'manual',text:'https://github.com/'+repo+'/pull/7\nClass: small\nLoss: delayed example'}]);
assert.equal(readRecord(repo,7).marks[id].cut.comment,entries()[0].id);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
const next=sitting();
assert.deepEqual(next.listed,[row.id]);
assert.deepEqual(next.manual,['manual']);
assert.match(next.release,/^[a-f0-9]{40}$/);
assert(!next.checkDelay);
assert.match(entries()[0].text,/Keep open for the next sitting/);
reviewed(7,withFinding({key:'line-2'}));
fs.rmSync(file('shared-list'));
fs.writeFileSync(file('lose-confirmation'),'');
assert.throws(()=>delay('proof'),/Retry the same answer/);
assert.equal(readRecord(repo,7).marks[id].cut.comment,'pending');
const ask=questionAsked();
fs.rmSync(file('shared-list'));
decision('risk',ask,'reject','no');
assert.throws(()=>delay('small'),/owner was asked/);
fs.rmSync(file('decision'));
delay('proof'); delay('proof');
assert(!fs.existsSync(file('decision')));
assert.equal(entries().length,1);
assert.equal(ask.key,R.markQuestion(readRecord(repo,7),id,readRecord(repo,7).marks[id]).key);
assert.match(entries()[0].text,/Approval: risk/);
await reject('',/answered owner card/,[7],'',{change:null});
sql("DELETE FROM transcript WHERE event->>'$.id'='risk'");
event('decision',{id:'risk',request:ask,result:{key:ask.key,outcome:'withdrawn',choice:''},answer:{withdrawn:{by:'cli',reason:'Ask again'}}});
delay('proof');
assert.notEqual(JSON.parse(fs.readFileSync(file('decision'))).key,ask.key);
assert.match(entries().at(-1).text,/Replaces comment: 1/);
assert.equal(sitting().listed.length,1);
sql("DELETE FROM transcript WHERE event->>'$.id'='risk'");
reviewed(7,withFinding({key:'line-1'}));
fs.rmSync(file('shared-list'));
delay('small');
delay('proof');
assert.deepEqual(sitting().waiting,[id]);
assert.deepEqual(sitting().duplicates,[]);
await reject('',/Await owner decision risk/,[7],'',{change:null});
""")

    def test_review_then_settle_then_land(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
assert.throws(()=>cli('settle','7'),/There is no review/);
let broken=second.name;
says=(name,brief,again)=>name===first.name&&!again?{findings:[note({serious:true})]}:name===broken?{fault:'wrong-model'}:{};
const one=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.equal(one.outcome,'incomplete',JSON.stringify(one));
assert.deepEqual(one.agents.map(c=>c.name).sort(),['review-'+first.name,'review-'+second.name].sort());
same(one.sends.map(s=>s.thread),['lead-thread','lead-thread']); assert.match(one.sends[0].body,/found 1 serious so far/);
assert.match(one.sends[1].body,new RegExp('1 findings to answer, 0 that stop nothing\\. Not finished: '+second.name+'\\. Another model ran for '+second.name+'\\. Run change review 7 again\\..*change settle 7 and mark each one that says NOT MARKED'));
same([recordDir(7),path.join(recordDir(7),'1.json')].map(name=>fs.statSync(name).mode&0o777),[0o700,0o600]);
assert(fs.readdirSync(recordDir(7)).every(name=>/^\d+\.json$/.test(name)),'no temporary file is left');
const brief=one.agents[0].brief;
for(const text of ['These instructions are complete.','Open whatever else helps you judge the change.','line-2: 2. Include the second file.','exclusion-1: No renames.','diff '+base+' '+head,'It may break one of the owner']) assert(brief.includes(text),text);
assert(brief.indexOf('what would break for a user')<brief.indexOf('what could be deleted')&&brief.indexOf('what could be deleted')<brief.indexOf('3. rows'));
await reject('',new RegExp(second.name+' has not finished; 1-'+first.name+'-1 is not marked'),[7],'',{change:null});
// Again: only the reviewer that did not finish.
broken='';
const two=await review();
assert.equal(two.outcome,'reviewed'); assert.equal(two.record.rounds.length,1);
assert.deepEqual(two.agents.map(c=>c.name),['review-'+second.name]);
const id='1-'+first.name+'-1';
assert.match(cli('settle','7'),new RegExp(id+' \\| NOT MARKED \\| serious'));
assert.throws(()=>cli('settle','7',id,'declined'),/Give a reason/);
assert.throws(()=>cli('settle','7',id,'fixed','--owner'),/Use change settle/);
// The lead can say a serious risk is not real. Leaving a real one for later is the owner's call.
fs.rmSync(file('decision'),{force:true});
assert.throws(()=>cli('settle','7',id,'follow-up','Fix it next week.'),/serious\. .*no question.*repair.*fixed.*wrong.*declined.*what you checked.*--owner.*question card.*owner.*approve/i);
assert.throws(()=>cli('settle','7',id,'follow-up'),/repair.*declined.*--owner.*question card/i);
assert(!fs.existsSync(file('decision')));
await reject('',new RegExp(id+' is not marked'),[7],'',{change:null});
// A refusal saves nothing.
const seats=process.env.SEAT_MODELS_PATH;
process.env.SEAT_MODELS_PATH=file('none.json');
assert.throws(()=>cli('settle','7',id,'fixed'));
process.env.SEAT_MODELS_PATH=seats;
assert.equal(readRecord(repo,7).marks[id],undefined);
assert.match(cli('settle','7',id,'declined','It is meant to.'),/must name what you checked: a code line, a test or a run\.[^]*is complete/);
assert(!fs.existsSync(file('decision')));
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
assert.match(cli('settle','7',id,'declined','It is meant to.','--owner','--question','Keep this risk left as it is?','--approve','Merge now with this behavior','--reject','Hold and fix','--happened','2026-01-02 Reviewer flagged this.','--today','Awaits your decision.'),/Asked the owner: card risk/);
assert.match(JSON.parse(fs.readFileSync(file('decision'))).decision,/left as it is/);
await reject('',/Await owner decision risk/,[7],'',{change:null});
assert.match(cli('settle','7',id,'follow-up','Fix it next week.','--owner','--question','Leave this risk left for a follow-up?','--approve','Merge now and fix next week','--reject','Hold until fixed','--happened','2026-01-02 Reviewer flagged follow-up.','--today','Awaits your decision.'),/Asked the owner: card risk/);
checkQuestion(record.story.what,'Fix it next week.');
assert.match(JSON.parse(fs.readFileSync(file('decision'))).decision,/left for a follow-up/);
await reject('',/Await owner decision risk/,[7],'',{change:null});
assert.throws(publishCheck,/Await owner decision risk/);
const ask=JSON.parse(fs.readFileSync(file('decision')));
decision('risk',ask,'reject','no');
assert.throws(publishCheck,/answered owner card/);
// The owner's "no" stands until the finding is fixed or the owner says yes.
for(const kind of ['declined','follow-up']) assert.throws(()=>cli('settle','7',id,kind,'It is meant to.'),/The owner was asked about .*--owner/);
await reject('',/answered owner card/,[7],'',{change:null});
sql("DELETE FROM transcript WHERE event->>'$.id'='risk'");
decision('risk',ask,'approve','yes');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
github(d=>Object.assign(d[7],{state:'closed',merged:true}));
publishCheck();
github(d=>d[7].head.sha=member);
assert.throws(publishCheck,/reviewed commit/);
""")

    def test_a_withdrawn_question_allows_a_new_mark_but_never_cancels_an_answer(self):
        self.journey(r"""
const id='1-'+first.name+'-1';
const start=()=>reviewed(7,marked('follow-up',{card:'risk'},{serious:true}));
start();
const request=R.markQuestion(readRecord(repo,7),id,mark('follow-up'));
const withdrawn={card:'risk',reason:'Sent by mistake.'};
const decline=()=>cli('settle','7',id,'declined','The test for two spaces passes.');
const close=(key=request.key)=>event('decision',{id:'risk',request,result:{key,outcome:'withdrawn',choice:''},
 answer:{withdrawn:{by:'cli',reason:withdrawn.reason}}});
const clear=()=>sql("DELETE FROM transcript WHERE event->>'$.id'='risk'");
assert.throws(decline,/The owner was asked/);
event('decision',{id:'risk',request});
assert.throws(decline,/The owner was asked/);
clear();
close(request.key+'-other');
assert.throws(decline,/The owner was asked/);
clear();
close();
event('decision',{id:'pending',request:{...request,key:request.key+'-pending'}});
assert.throws(decline,/The owner was asked/);
sql("DELETE FROM transcript WHERE event->>'$.id'='pending'");
assert.throws(()=>cli('settle','7',id,'follow-up','Later.'),/question card/);
fs.rmSync(file('decision'),{force:true});
decline();
assert(!fs.existsSync(file('decision')));
const current=()=>readRecord(repo,7).marks[id];
same([current().mark,current().card,current().withdrawn],['declined','',withdrawn]);
const action=log().findLast(row=>row.action==='change-settle'&&row.finding===id);
same(JSON.parse(cli('replay',action.change_id)).withdrawn,withdrawn);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
start();
clear();
const timeout={key:request.key,outcome:'timeout',choice:''};
event('decision',{id:'risk',request,result:timeout,answer:{}});
assert.throws(decline,/The owner was asked/);
clear();
event('decision',{id:'risk',request,result:timeout,answer:{withdrawn:{by:'cli',reason:withdrawn.reason}}});
cli('settle','7',id,'fixed');
same([current().card,current().withdrawn],['',withdrawn]);
await reject('',/fixed but not rechecked/,[7],'',{change:null});
start();
clear();
close();
decision('old',{...request,key:R.markKey(readRecord(repo,7),id)+'earlier'},'reject','no');
assert.throws(decline,/The owner was asked/);
await reject('',/answered owner card/,[7],'',{change:null});
""")

    def test_withdrawing_a_duplicate_keeps_approval_only_for_the_identical_risk(self):
        self.journey(r"""
const id='1-'+first.name+'-1';
const original=mark('follow-up',{card:'original',at:'2026-12-21T00:00:00Z'});
reviewed(7,marked('follow-up',original,{serious:true}));
const reviewRecord=readRecord(repo,7);
const approved=R.markQuestion(reviewRecord,id,original);
event('decision',{id:'off',name:'off-notice',request:approved,result:{key:approved.key,outcome:'off',choice:''}});
decision('original',approved,'approve','yes');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
const again=mark('follow-up',{card:'duplicate'});
addEntry(repo,7,()=>({type:'mark',id,mark:again}));
const request=R.markQuestion(reviewRecord,id,again);
await reject('',/Await owner decision duplicate/,[7],'',{change:null});
event('decision',{id:'duplicate',request,result:{key:request.key,outcome:'withdrawn',choice:''},
 answer:{withdrawn:{by:'cli',reason:'Asked twice.'}}});
event('decision',{id:'open',request:{...request,key:request.key+'-open'}});
await reject('',/Await owner decision duplicate/,[7],'',{change:null});
sql("DELETE FROM transcript WHERE event->>'$.id'='open'");
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
const changed=mark('follow-up',{card:'different',reason:'Leave another risk.',at:'2026-12-23T00:00:00Z'});
addEntry(repo,7,()=>({type:'mark',id,mark:changed}));
const other=R.markQuestion(reviewRecord,id,changed);
event('decision',{id:'different',request:other,result:{key:other.key,outcome:'withdrawn',choice:''},
 answer:{withdrawn:{by:'cli',reason:'Sent by mistake.'}}});
await reject('',/does not match|Await owner decision/,[7],'',{change:null});
decision('later',R.markQuestion(reviewRecord,id,{...original,at:'2026-12-21T12:00:00Z'}),'reject','no','',
 {answer:{answeredAt:'2026-12-19T00:04:00Z'}});
await reject('',/answered owner card/,[7],'',{change:null});
""")

    def test_the_owners_no_holds_when_a_later_round_gives_the_fault_a_new_number(self):
        self.journey(r"""
const id='1-'+first.name+'-1', later='2-'+first.name+'-1', last='3-'+first.name+'-1', why='It charges twice.';
const ask=()=>JSON.parse(fs.readFileSync(file('decision')));
const forget=()=>sql("DELETE FROM transcript WHERE event->>'$.id'='risk'");
// Move main so every attempt gets a whole review before testing the owner's decision.
const fix=(name,text)=>{
 data.base=commit('main-'+name,data.base,{unrelated:name});
 git('switch','-q','--detach',data[7].head.sha);
 git('merge','-q','--no-edit',data.base);
 data[7]=pin(commit(name,git('rev-parse','HEAD'),{'price.py':text}));
};
const tried=()=>{ fs.rmSync(file('decision'),{force:true}); return land('',[7],'',{change:null}); };
says=()=>({findings:[note({breaks:why,serious:true})]});
await review(); cli('settle','7',id,'follow-up','Later.','--owner','--question','Defer this fix?','--approve','Merge now and fix later','--reject','Hold until fixed','--happened','2026-01-02 Reviewer flagged follow-up.','--today','Awaits your decision.');
const asked=ask();
cli('settle','7',id,'fixed'); fix('try-1',"print('a  b')\n");
says=()=>({findings:[note({key:id,breaks:'It still charges twice.',serious:true})]});
await review(); cli('settle','7',later,'declined','price.py:1 charges once.');
const refused=async as=>{ const out=await tried(); assert.equal(out.outcome,'refused',JSON.stringify(out)); assert(out.summary.includes(as+', and the owner said no to this fault. Fix it'),out.summary); assert(!fs.existsSync(file('decision')),'he is not asked again'); };
// Without an answer it merges as before: only a no holds.
assert.equal((await tried()).outcome,'merged'); Object.assign(data[7],{state:'open',merged:false});
decision('risk',asked,'reject','no'); await refused(later+' is '+id+' again');
// The lead cannot ask him again under the new number, whatever mark it has.
for(const kind of ['declined','follow-up']) assert.throws(()=>cli('settle','7',later,kind,'It is rare.','--owner','--question','Accept this risk?','--approve','Merge now','--reject','Hold and fix','--happened','2026-01-02 Reviewer flagged this again.','--today','Awaits your decision.'),new RegExp(later+' is '+id+' again, and the owner said no to this fault\\. Fix it'));
assert(!fs.existsSync(file('decision')));
// A third number, and one that nobody has to mark because the fault is older than the change.
cli('settle','7',later,'fixed'); fix('try-2',"print('a   b')\n");
says=()=>({findings:[note({key:later,breaks:'It charges twice at night.',serious:true,already:true})]});
// The third round no longer rechecks the first number, but it still hears of the no.
const round3=await review(), {brief}=round3.agents[0], no=brief.slice(brief.indexOf('The owner said no to leaving these faults in.'),brief.indexOf('This change was reviewed before.'));
assert.equal(no.split('\n')[1],id+': price.py:1 '+why); assert(no.includes('give its ID as the key')); assert(no.includes('start fitsReason with its ID and a colon')); same(no.trim().split('\n').length,2);
await refused(last+' is '+id+' again');
// The lead is asked to look for one that names no number, but not when there is nothing to read.
assert(round3.sends.at(-1).body.includes('The owner said no to '+id+': check yourself whether a finding without that ID is the same fault. If it is, fix it.'),round3.sends.at(-1).body);
// A real repair ends it, and so does his yes.
cli('settle','7',last,'fixed'); fix('try-3',"print('a    b')\n"); says=()=>({}); assert(!(await review()).sends[0].body.includes('said no to'));
assert.equal((await tried()).outcome,'merged');
Object.assign(data[7],{state:'open',merged:false});
fix('try-4',"print('a     b')\n"); says=()=>({findings:[note({key:id,breaks:'It charges twice again.',serious:true})]}); await review(); cli('settle','7','5-'+first.name+'-1','declined','It is meant to.');
await refused('5-'+first.name+'-1 is '+id+' again');
forget(); decision('risk',asked,'approve','yes'); assert.equal((await tried()).outcome,'merged');
""")

    def test_one_seat_cannot_merge_even_with_an_old_policy(self):
        self.journey(r"""
setReviewRule(undefined);
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first]);
await reject('',/distinct configured families/);
reviewed(7,withFinding({serious:true}));
assert.throws(()=>cli('settle','7','1-'+first.name+'-1','fixed'),/distinct configured families/);
same(readRecord(repo,7).marks,{});
""")

    def test_removing_an_unfinished_reviewer_needs_a_new_selection(self):
        self.journey(r"""
const all=seatModels.reviewers, pair=all.filter(r=>r.instanceId!=='claudeAgent');
setReviewRule('any-two');
const select=async seats=>{
 process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=seats);
 const result=await review();
 const {run:id,head}=result.record.rounds.at(-1);
 event('review',{id,request:{repo,pr:7}});
 const accounts=seats.map(r=>r.instanceId);
 event('step',{id,name:'review-panel',answer:JSON.stringify(JSON.stringify({value:{head,accounts}}))});
 return result;
};
const missing=all.find(r=>!pair.includes(r));
says=name=>name===missing.name?{fault:'wrong-model'}:{};
const partial=await select(all);
same(partial.outcome,'incomplete');
same(partial.record.rounds.at(-1).reviewers.length,2);
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=pair);
const status=cli('settle','7');
await reject('',/has not finished/,[7],'',{change:null});
assert(status.includes(missing.name+' has not finished'),status);
const next=await select(pair);
same(next.record.rounds.length,2);
assert.match(cli('settle','7'),/is complete/);
same((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_only_the_workflow_can_choose_a_pair(self):
        self.journey(r"""
const three=seatModels.reviewers;
assert.equal(three.length,3);
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=three);
setReviewRule('any-two');
const meter=path.join(scratchHome,'.local/share/steward-checks/allowance-check.ts');
fs.mkdirSync(path.dirname(meter),{recursive:true});
const accounts=three.slice(0,2).map(r=>r.instanceId);
fs.writeFileSync(meter,'console.log(JSON.stringify('+JSON.stringify({rule:'any-two',accounts})+'))');
const one=await review();
assert.equal(one.agents.length,2,JSON.stringify(one));
const last=one.record.rounds.at(-1);
const lead=last.run;
event('review',{id:lead,request:{repo,pr:7}});
const proof={head:last.head,accounts,rule:'any-two'};
const writeProof=panel=>event('step',{id:lead,name:'review-panel',answer:JSON.stringify(JSON.stringify({value:panel}))});
writeProof({...proof,head:'b'.repeat(40)});
assert.throws(publishCheck,/has not finished/);
assert.match(cli('settle','7'),/Still open/);
sql("DELETE FROM transcript WHERE kind='step'");
assert.throws(publishCheck,/has not finished/);
writeProof(proof);
assert.match(cli('settle','7'),/is complete/);
publishCheck();
github(d=>d.fault='red');
assert.throws(publishCheck,/Require successful GitHub Actions ci-ok/);
github(d=>d.fault='');
const unfinished=structuredClone(one.record);
unfinished.rounds.at(-1).reviewers.pop();
saveRecord(unfinished);
assert.throws(publishCheck,/has not finished/);
saveRecord(one.record);
setReviewRule('three');
assert.throws(publishCheck,/has not finished/);
reviewed(7);
publishCheck();
saveRecord(one.record);
assert.match(cli('settle','7'),/Still open/);
await reject('',/has not finished/,[7],'',{change:null});
setReviewRule('any-two');
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[three[0]]);
await reject('',/distinct configured families/,[7],'',{change:null});
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=three);
const forged=structuredClone(one.record);
forged.rounds[0].required=[three[0]];
saveRecord(forged);
assert.match(cli('settle','7'),/Still open/);
await reject('',/has not finished/,[7],'',{change:null});
saveRecord(one.record);
same((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_replacement_after_the_first_check_gets_the_earlier_record(self):
        self.journey(r"""
const roster=seatModels.reviewers;
assert.equal(roster.length,3);
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=roster);
setReviewRule('any-two');
const meter=path.join(scratchHome,'.local/share/steward-checks/allowance-check.ts');
fs.mkdirSync(path.dirname(meter),{recursive:true});
const accounts=roster.slice(0,2).map(r=>r.instanceId);
fs.writeFileSync(meter,'console.log(JSON.stringify('+JSON.stringify({rule:'any-two',accounts})+'))');
const fix=(name,text)=>{ data[7]=pin(commit(name,data[7].head.sha,{'price.py':text})); };
let bad=true;
says=name=>name===first.name&&bad?{findings:[note({serious:true})]}:{};
const one=await review();
same(one.agents.length,2);
const prove=result=>{
 const id=result.record.rounds.at(-1).run;
 event('review',{id,request:{repo,pr:7}});
 event('step',{id,name:'review-panel',answer:JSON.stringify(JSON.stringify({value:{head:result.record.rounds.at(-1).head,accounts}}))});
};
prove(one);
const chat=one.record.rounds[0].reviewers.find(r=>r.name===first.name).thread; assert(chat);
openThread(chat);
for(const answer of one.record.rounds[0].reviewers) delete answer.thread;
saveRecord(one.record);
cli('settle','7','1-'+first.name+'-1','fixed'); fix('try-1',"print('a  b')\n");
// The repair is not done: only the reviewer who raised it reads it, in its own chat, and the others are not woken.
const two=await review(); prove(two);
same(two.agents.map(c=>c.name),['review-'+first.name]); same(two.agents[0].thread?.threadId,chat);
same(two.record.rounds[1].look,'first'); same(two.record.rounds[1].required.map(r=>r.name),[first.name]);
assert.match(two.sends.at(-1).body,/First look: only .* did not accept it yet\. The other reviewers were not started, so nothing is still running\./);
await reject('',/has not finished/,[7],'',{change:null});
// It is done: the raiser says so, then all three read the final commit as before, and it can land.
cli('settle','7','2-'+first.name+'-1','fixed'); fix('try-2',"print('a   b')\n"); bad=false;
accounts[1]=roster[2].instanceId;
fs.writeFileSync(meter,'console.log(JSON.stringify('+JSON.stringify({rule:'any-two',accounts})+'))');
const three=await review(); prove(three);
same(three.agents.map(c=>c.name),['review-'+first.name,...[first,roster[2]].map(s=>'review-'+s.name+'-full')]);
same(three.record.rounds.map(r=>r.look||'whole'),['whole','first','first','whole']);
assert(three.agents.slice(1).every(c=>!c.thread)); assert.match(three.sends.at(-1).body,/First look: passed by [^.]*\. The full review has finished\./);
assert.match(three.agents.at(-1).brief,/Earlier review rounds/);
assert(three.agents.at(-1).brief.includes('1-'+first.name+'-1'));
assert(three.record.rounds.at(-1).reviewers.find(r=>r.name===roster[2].name).covered.includes('2-'+first.name+'-1'));
same((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_after_a_fix_only_its_raiser_looks_first_in_its_own_chat(self):
        self.journey(r"""
const third={...seatModels.reviewers[2],name:'third'};
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second,third]);
const fix=(name,text)=>{ data[7]=pin(commit(name,data[7].head.sha,{'price.py':text})); };
let bad=true;
says=name=>name===first.name&&bad?{findings:[note({serious:true})]}:{};
const one=await review();
same(one.agents.length,3);
const chat=one.record.rounds[0].reviewers.find(r=>r.name===first.name).thread; assert(chat);
openThread(chat);
for(const answer of one.record.rounds[0].reviewers) delete answer.thread;
saveRecord(one.record);
cli('settle','7','1-'+first.name+'-1','fixed'); fix('try-1',"print('a  b')\n");
// The repair is not done: only the reviewer who raised it reads it, in its own chat, and the others are not woken.
const two=await review();
same(two.agents.map(c=>c.name),['review-'+first.name]); same(two.agents[0].thread?.threadId,chat);
same(two.record.rounds[1].look,'first'); same(two.record.rounds[1].required.map(r=>r.name),[first.name]);
assert.match(two.sends.at(-1).body,/First look: only .* did not accept it yet\. The other reviewers were not started, so nothing is still running\./);
await reject('',/has not finished/,[7],'',{change:null});
// It is done: the raiser says so, then all three read the final commit as before, and it can land.
cli('settle','7','2-'+first.name+'-1','fixed'); fix('try-2',"print('a   b')\n"); bad=false;
const three=await review();
same(three.agents.map(c=>c.name),['review-'+first.name,...[first,second,third].map(s=>'review-'+s.name+'-full')]);
same(three.record.rounds.map(r=>r.look||'whole'),['whole','first','first','whole']);
assert(three.agents.slice(1).every(c=>!c.thread)); assert.match(three.sends.at(-1).body,/First look: passed by [^.]*\. The full review has finished\./);
same((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_the_notice_calls_the_full_review_finished_only_when_every_reviewer_is(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=name=>name===first.name?{findings:[note({serious:true})]}:{};
await review();
cli('settle','7','1-'+first.name+'-1','fixed');
data[7]=pin(commit('fix',data[7].head.sha,{'price.py':"print('a  b')\n"}));
says=name=>name===second.name?{fault:'wrong-model'}:{};
const partial=await review();
same(partial.outcome,'incomplete');
const body=partial.sends.at(-1).body;
assert(body.includes('Not finished: '+second.name+'. First look: passed by '+first.name+'. '),body);
assert.doesNotMatch(body,/full review has finished/i);
says=()=>({}); const retried=await review(); same(retried.outcome,'reviewed'); same(retried.agents.map(a=>a.name),['review-'+second.name]);
assert.match(retried.sends.at(-1).body,/The full review has finished\./); assert.doesNotMatch(retried.sends.at(-1).body,/First look/);
cli('settle','7','1-'+first.name+'-1','fixed');
data[7]=pin(commit('again',data[7].head.sha,{'price.py':"print('a   b')\n"}));
says=()=>{ process.env.SEAT_MODELS_PATH=path.join(scratchHome,'gone.json'); return {}; };
const stopped=await review(); same(stopped.outcome,'refused'); same(stopped.agents.length,1);
assert(stopped.summary.startsWith('First look: passed by '+first.name+'. seat models file '+process.env.SEAT_MODELS_PATH+' is missing'),stopped.summary);
assert(stopped.summary.endsWith('. The other reviewers were not started, so nothing is still running.')); assert(stopped.sends.at(-1).body.includes(stopped.summary));
""")

    def test_retry_uses_the_chat_that_answered_and_resumes_the_whole_review(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=()=>({fault:'wrong-model'});
same((await review()).outcome,'incomplete');
says=name=>name===first.name?{fits:false,fitsReason:'The checklist changed.'}:{};
const retry=await review();
same(retry.record.rounds.length,1);
const chat=retry.record.rounds[0].reviewers.find(r=>r.name===first.name).thread;
openThread(chat);
for(const file of fs.readdirSync(recordDir(7))){
 const pathName=path.join(recordDir(7),file), entry=JSON.parse(fs.readFileSync(pathName));
 if(entry.type==='answer'){ delete entry.reviewer.thread; fs.writeFileSync(pathName,JSON.stringify(entry)); }
}
cli('settle','7',doubt(first),'fixed','Restored line 2.');
data[7]=pin(commit('fix',data[7].head.sha,{'price.py':"print('a  b')\n"}));
says=()=>({fits:false,fitsReason:'The date changed.'});
const firstCheck=await review();
same(firstCheck.agents.map(a=>a.thread?.threadId),[chat]);
cli('settle','7','2-'+first.name+'-fits','wrong','The date was requested.','price.py:1');
says=()=>({fault:'wrong-model'});
const interrupted=await review();
same(interrupted.outcome,'incomplete');
same(interrupted.record.rounds[2].reviewers,[]);
assert(interrupted.agents[0].brief.includes('The date changed. The lead marked that declined (The date was requested.)'));
says=()=>({});
const resumed=await review();
same(resumed.agents.length,2);
same(resumed.record.rounds.map(r=>r.look||'whole'),['whole','first','whole']);
same((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_fixes_marked_after_an_empty_round_go_to_the_original_reviewers(self):
        self.journey(r"""
const third={...seatModels.reviewers[2],name:'third'};
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second,third]);
says=name=>name===third.name?{}:{fits:false,fitsReason:'Missing line 1.'};
const original=await review();
data[7]=pin(commit('fix',data[7].head.sha,{'price.py':"print('a  b')\n"}));
says=()=>({fault:'wrong-model'});
same((await review()).record.rounds[1].reviewers,[]);
for(const seat of [first,second]) cli('settle','7',doubt(seat),'fixed','Restored line 2.');
says=name=>name===first.name?{fits:false,fitsReason:'Still missing.'}:{};
const retry=await review();
same(retry.agents.map(c=>c.name),[first,second].map(s=>'review-'+s.name));
same(retry.agents.map(c=>c.thread?.threadId),[first,second].map(s=>original.record.rounds[0].reviewers.find(r=>r.name===s.name).thread));
same(retry.record.rounds.map(r=>r.look||'whole'),['whole','whole','first']);
await reject('',/has not finished/,[7],'',{change:null});
""")

    def test_two_raisers_finish_before_the_whole_round_even_after_a_decline(self):
        self.journey(r"""
const third={...seatModels.reviewers[2],name:'third'};
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second,third]);
says=name=>name===third.name?{}:{findings:[note({serious:true})]};
const one=await review();
for(const s of [first,second]) cli('settle','7','1-'+s.name+'-1','fixed');
data[7]=pin(commit('fix',data[7].head.sha,{'price.py':"print('a  b')\n"}));
says=name=>name===second.name?{fault:'wrong-model'}:{fits:false,fitsReason:'Missing line 1.'};
const partial=await review();
same(partial.outcome,'incomplete');
same(partial.agents.length,2);
assert.match(partial.sends.at(-1).body,/First look: incomplete\. The other reviewers were not started, so nothing is still running\./);
assert.doesNotMatch(partial.summary,/did not accept/);
for(const agent of partial.agents) assert(one.record.rounds[0].reviewers.some(r=>r.thread===agent.thread.threadId));
cli('settle','7','2-'+first.name+'-fits','wrong','Line 1 is covered.','price.py:1');
says=()=>({});
const next=await review();
same(next.agents.map(c=>c.name),['review-'+second.name,...[first,second,third].map(s=>'review-'+s.name+'-full')]);
same(next.trace.filter(r=>r.outcome==='recorded').map(r=>r.look||'whole'),['first','whole','whole','whole']);
same((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_first_look_tells_the_lead_before_asking_for_missing_rows(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=name=>name===first.name?{findings:[note({serious:true})]}:{};
await review();
cli('settle','7','1-'+first.name+'-1','fixed');
data[7]=pin(commit('fix',data[7].head.sha,{'price.py':"print('a  b')\n"}));
let early=false;
says=(name,brief,again)=>{
 if(!again) return {rows:[],findings:[note({serious:true})]};
 early=threadSends().some(s=>s.body.includes('found 1 serious so far')&&!s.body.includes('other reviewers still read'));
 return {rows:[{key:'1-'+first.name+'-1',checked:'read'}]};
};
const rejected=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert(early);
same(rejected.outcome,'reviewed');
cli('settle','7','2-'+first.name+'-1','declined','Checked line 1.');
says=name=>name===second.name?{fault:'wrong-model'}:{};
const resumed=await review();
same(resumed.agents.length,2);
same(resumed.outcome,'incomplete');
assert.doesNotMatch(resumed.summary,/every reviewer read it/);
""")

    def test_reviewer_can_answer_while_another_reads_the_transcript(self):
        self.journey(r"""
const reader=require('node:child_process').spawn('sqlite3',['-bail',database]);
const exited=require('node:events').once(reader,'exit');
try {
 reader.stdin.write('BEGIN; SELECT count(*) FROM transcript;\n');
 await require('node:events').once(reader.stdout,'data');
 event('agent',{id:'reply'});
} finally {
 reader.stdin.end('COMMIT;\n');
 assert.equal((await exited)[0],0);
}
same(sql("SELECT count(*) FROM transcript WHERE event->>'$.id'='reply'"),'1');
""")

    def test_when_all_three_raised_a_fault_all_three_read_the_repair(self):
        self.journey(r"""
const third={...seatModels.reviewers[2],name:'third'};
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second,third]);
let bad=true;
says=()=>bad?{findings:[note({serious:true})]}:{};
await review();
for(const s of [first,second]) cli('settle','7','1-'+s.name+'-1','fixed');
cli('settle','7','1-third-1','declined','The price is correct.');
data[7]=pin(commit('try-1',data[7].head.sha,{'price.py':"print('a  b')\n"})); bad=false;
script.together=true;
const answer=script.reply;
const reading=[];
script.reply=async(name,opts)=>{
 reading.push(name);
 await new Promise(setImmediate);
 assert.equal(reading.length,3,'all three reviewers must start before any answers');
 return answer(name,opts);
};
const two=await review();
assert.deepEqual(reading.sort(),[first,second,third].map(s=>'review-'+s.name).sort());
same(two.agents.length,3); same(two.record.rounds.map(r=>r.look||'whole'),['whole','whole']);
""")

    def test_google_review_settles_only_after_the_last_saved_answer(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
// Capture the actual record at the moment the CLI is called.
const snapshot=path.join(tmpRoot,'before-settlement');
fs.writeFileSync(t3Path,t3Text.replace("let inp = '';",`
if(process.argv[3]==='settle')fs.cpSync(${JSON.stringify(recordDir(7))},${JSON.stringify(snapshot)},{recursive:true});
let inp = '';`));
const settled=()=>t3Calls().filter(c=>c.args[1]==='settle').map(c=>c.args);
says=(name,brief,again)=>{
 if(name!==second.name)return {};
 same(settled(),[]);
 return again?{findings:[note({serious:true})]}:{rows:[]};
};
const result=await review();
const google=result.record.rounds[0].reviewers.find(r=>r.name===second.name);
assert.equal(result.outcome,'reviewed');
assert.equal(result.agents.find(a=>a.name.endsWith('-again')).thread.threadId,google.thread);
same(settled(),[['thread','settle',google.thread]]);
const entries=fs.readdirSync(snapshot).map(f=>JSON.parse(fs.readFileSync(path.join(snapshot,f))));
const savedGoogle=entries.find(e=>e.reviewer?.thread===google.thread && !e.reviewer.skipped.length);
assert.equal(savedGoogle.findings[0].breaks,'It loses a space.');
const finding=result.record.findings[0];
cli('settle','7',finding.id,'fixed');
data[7]=pin(commit('fix',data[7].head.sha,{'price.py':"print('a  b')\n"}));
says=()=>({});
const repair=await review();
assert.equal(repair.agents[0].thread.threadId,google.thread);
assert.equal(repair.record.findings[0].breaks,finding.breaks);
assert.equal(settled()[0][2],google.thread);
""")

    def test_failed_release_keeps_the_verdict_and_names_the_chat(self):
        self.journey(r"""
setSendMode('fail');
const result=await review();
const google=result.record.rounds[0].reviewers.find(r=>r.name===second.name);
assert.equal(result.outcome,'reviewed');
assert(result.summary.includes('Retry with t3 thread settle '+google.thread),result.summary);
""")

    def test_only_the_claude_reviewer_leaves_plan_mode(self):
        self.journey(r"""
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
same([first,second].map(seat=>seat.instanceId),['claudeAgent','antigravity'],'one Claude reviewer and one other');
const {agents}=await review();
same(agents.map(c=>[c.name,c.interactionMode]).sort(),[['review-'+first.name,'default'],['review-'+second.name,'plan']].sort(),'mode');
""")

    def test_a_small_repair_needs_no_card_and_one_reviewer_can_send_it_to_the_owner(self):
        self.journey(r"""
const small=(change={})=>{
 const {card:_,sha256:__,...rest}=record;
 fs.writeFileSync(file('intent.json'),JSON.stringify({...rest,examples:['You type a price and its spaces stay.'],small:{reason:'It repairs one of our own tests.',repaired:'Repaired the price test.'},...change}));
 cli('intent','intent.json');
 assert.match(cli('brief','intent.json'),/'New for you: Repaired the price test\.'/);
 return JSON.parse(fs.readFileSync(file('intent.json')));
};
const request=small();
assert.equal(request.card,'');
assert.throws(()=>cli('intent','intent.json','--ask'),/Take out small to ask the owner/);
assert.throws(()=>small({exceptions:['spend']}),/exceptions is not small/);
assert.throws(()=>small({small:{reason:'It repairs one of our own tests.',repaired:' '}}),/one line in small\.repaired/);
small();
data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+request.sha256)+'\nNew for you: nothing  new';
const seen=await review();
assert.equal(seen.outcome,'reviewed',JSON.stringify(seen.summary));
for (const {brief} of seen.agents) {
 assert.match(brief,/The owner was not asked\. The lead says this is a small repair .*"It repairs one of our own tests\.".*Afterwards he reads only this: "Repaired the price test\."/);
 assert.match(brief,/update of an outside library that closes known security flaws, that he would not notice and that one step undoes/);
 assert.match(brief,/It is not small if he would notice it, if it is not one-step reversible, or if it cuts something, weakens safety or proof, costs money, touches access, sign-ins, data, privacy, or any other security behavior, changes a promise, or touches the work computer in a new way\./);
 assert.match(brief,/Set fits to false if the diff changes anything beyond that narrow scope/);
 assert.doesNotMatch(brief,/Treat it as approved/);
}
const {card:_c,sha256:_s,...libRest}=record;
fs.writeFileSync(file('intent.json'),JSON.stringify({...libRest,examples:['You type a price and its spaces stay.'],small:{reason:'Bumps an outside library lockfile to close a known CVE; unnoticeable and one-step reversible.',repaired:'Updated foo library to 1.2.4 to close CVE-2026-0001 — held by code.'}}));
cli('intent','intent.json');
cli('brief','intent.json');
const libRequest=JSON.parse(fs.readFileSync(file('intent.json')));
data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+libRequest.sha256);
const libSeen=await review();
assert.equal(libSeen.outcome,'reviewed',JSON.stringify(libSeen.summary));
for (const {brief} of libSeen.agents) {
 assert.match(brief,/Bumps an outside library lockfile to close a known CVE/);
 assert.match(brief,/Updated foo library to 1\.2\.4 to close CVE-2026-0001 — held by code\./);
 assert.match(brief,/Set fits to false if the diff changes anything beyond that narrow scope/);
}
small();
data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+request.sha256);
reviewed(7,doubted([first,'declined']));
await reject('',/Await owner decision fits,/,[7],'',{change:null});
const ask=JSON.parse(fs.readFileSync(file('decision')));
checkQuestion(request.small.repaired,record.story.what,'You were not asked before');
assert.match(ask.decision,/^Merge this repair although a reviewer objects\? You were not asked before, because the lead called it a small repair\./);
decision('fits',ask,'reject','no');
await reject('',/answered owner card/,[7],'',{change:null});
sql("DELETE FROM transcript WHERE event->>'$.id'='fits'");
const ops=path.join(tmpState,'agent-ops'), news=path.join(ops,'waiting-main.json'); fs.mkdirSync(ops,{recursive:true});
const lands=async()=>{
 fs.rmSync(news,{force:true});
 const got=await land('',[7],'',{change:null});
 assert.equal(got.outcome,'merged',JSON.stringify(got.summary));
 assert.match(JSON.parse(fs.readFileSync(news)).map(item=>item.text).join(),/\nSmall repair: Repaired the price test\.$/);
 return got;
};
fs.rmSync(file('decision'),{force:true}); reviewed(7);
const told=await land('',[7],'',{change:null});
same(told.sends.map(s=>s.thread),['coord-thread',mainThread]);
assert.match(told.sends[1].body,/^(?!.*Merged)[^]*Small repair: Repaired the price test\.$/);
assert.equal(fs.existsSync(file('decision')),false);
fs.writeFileSync(path.join(ops,'notice-minutes'),'catch-up');
await lands();
const catchUp=execFileSync('python3',['-c',`
import shutil, sys
from pathlib import Path
sys.path.insert(0, "tests/fleet-view")
from test_fleet_view import CatchUp
case = CatchUp()
try:
    case.setUp()
    workflows = Path(case.home()) / ".t3/workflows"
    workflows.mkdir(parents=True)
    (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";')
    shutil.copyfile(sys.argv[1], case.state / "waiting-main.json")
    print(case.view(HOME=case.home()))
finally:
    case.doCleanups()
`,news],{cwd:repoRoot,encoding:'utf8'});
assert.match(catchUp,/# Unread results and answers[^]*Small repair: Repaired the price test\./);
fs.rmSync(news); fs.mkdirSync(news); reviewed(7);
const direct=await land('',[7],'',{change:null});
same(direct.sends.map(s=>s.thread),[mainThread]);
assert.match(direct.sends[0].body,/^(?!.*Merged)[^]*Small repair: Repaired the price test\.$/);
assert.match(JSON.stringify(direct),/Could not save the merge for main/);
const ownText=data[7].body; data[7].body=pin(data[7].head).body; reviewed(7);
const ordinary=await land('',[7],'',{change:null});
same(ordinary.sends.map(s=>s.thread),[]);
assert.match(JSON.stringify(ordinary),/Could not save the merge for main/);
data[7].body=ownText;
fs.rmdirSync(news);
fs.rmSync(recordDir(7),{recursive:true,force:true});
says=name=>name===first.name?{fits:false,fitsReason:'He would notice it.'}:{};
await review();
await reject('',/does not fit/,[7],'',{change:null});
cli('settle','7',doubt(first),'fixed','It no longer changes what he sees.');
git('switch','-q','price'); fs.writeFileSync(file('price.py'),"print('a      b')\n"); git('commit','-qam','Change it'); git('push','-q','origin','price');
const kept=data[7].body; data[7]=pin(git('rev-parse','HEAD')); data[7].body=kept;
await reject('',/review/,[7],'',{change:null});
says=()=>({});
const again=await review();
assert.match(again.agents.find(c=>c.name==='review-'+first.name).brief,/Last time you said it does not fit: He would notice it\./);
await lands();
reviewed(7,doubted([first,'declined'])); decision('fits',ask,'approve','yes');
const yes=await land('',[7],'',{change:null});
assert.equal(yes.outcome,'merged',JSON.stringify(yes.summary));
""")

    def test_a_small_repair_on_a_shared_path_still_needs_a_card(self):
        self.journey(r"""
const bars=JSON.parse(fs.readFileSync(process.env.BARS_PATH));
bars.shared_paths.push({remotes:['github.com/'+repo],paths:['price.py']});
process.env.BARS_PATH=file('bars.json');
fs.writeFileSync(process.env.BARS_PATH,JSON.stringify(bars));
const {card:_,sha256:__,...rest}=record, small={...rest,small:{reason:'It repairs one of our own tests.',repaired:'Repaired the price test.'}};
const request={...small,sha256:hashIntent(small),card:''};
fs.writeFileSync(path.join(dir,'intents',request.sha256+'.json'),JSON.stringify(request));
data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+request.sha256);
reviewed(7);
await reject('',/approved intent/,[7],'',{change:null});
bars.shared_paths=[]; fs.writeFileSync(process.env.BARS_PATH,JSON.stringify(bars));
await reject('',/Work here needs no card/,[7],'',{change:null});
""", repo="cartwmic/other")

    def test_a_review_may_start_before_the_owner_answers_and_a_merge_may_not(self):
        self.journey(r"""
// Ask for a request with another source, and let the PR cite it.
const ask=source=>{
 fs.writeFileSync(file('intent.json'),JSON.stringify({...record,source,examples:['You type a price and its spaces stay.']}));
 const said=cli('intent','intent.json','--ask');
 const request=JSON.parse(fs.readFileSync(file('intent.json')));
 cite(request); assert(said.split('\n').includes('Intent: '+request.sha256));
 return request;
};
const cite=request=>{ data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+request.sha256); };
const refused=async why=>{ const out=await review(); assert.equal(out.outcome,'refused'); assert.match(out.summary,why); assert.equal(out.agents.length,0); };
const asked=ask('owner-2');
const early=await review();
assert.equal(early.outcome,'reviewed',JSON.stringify(early.summary));
await reject('',new RegExp('Await owner decision '+asked.card+', then retry land'),[7],'',{change:null});
// Another text needs its own review, also when the owner approved it.
const changed=ask('owner-3');
decision(changed.card,question(changed),'approve','yes');
await reject('',/the last review is for an earlier approved text/,[7],'',{change:null});
cite(asked);
decision(asked.card,question(asked),'approve','yes');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
assert.equal(readRecord(repo,7).rounds.length,1,'the early review is the one that counts');
const no=ask('owner-4');
decision(no.card,question(no),'reject','no');
await refused(/The owner did not approve this request/);
const forged=ask('owner-5');
decision(forged.card,question(forged),'approve',null,'',{answer:{answeredBy:'client',answeredBySession:'other',ownerMessage:undefined}});
await refused(/Use the owner card/);
const none={...ask('owner-6'),card:''};
fs.writeFileSync(path.join(dir,'intents',none.sha256+'.json'),JSON.stringify(none));
await refused(/Shared work requires an approved intent/);
""")
        # Personal work needs no card. If the owner was asked all the same, it waits for the answer too.
        self.journey(r"""
fs.writeFileSync(file('intent.json'),JSON.stringify({...record,source:'owner-2',examples:['You type a price and its spaces stay.']}));
cli('intent','intent.json','--ask');
const asked=JSON.parse(fs.readFileSync(file('intent.json')));
data[7].body=data[7].body.replace(/^Intent: .*$/m,'Intent: '+asked.sha256);
reviewed(7);
await reject('',new RegExp('Await owner decision '+asked.card+', then retry land'),[7],'',{change:null});
decision(asked.card,question(asked),'reject','no');
await reject('',/answered owner card/,[7],'',{change:null});
sql("DELETE FROM transcript WHERE event->>'$.id'='"+asked.card+"'");
decision(asked.card,question(asked),'approve','yes');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""", repo='cartwmic/scratch')

    def test_a_finding_the_owner_refused_can_be_fixed(self):
        self.journey(r"""
reviewed(7,marked('declined',{card:'risk'}));
const id='1-'+first.name+'-1';
decision('risk',R.markQuestion(readRecord(repo,7),id,mark('declined')),'reject','no');
await reject('',/answered owner card/,[7],'',{change:null});
cli('settle','7',id,'fixed');
await reject('',/marked fixed but not rechecked/,[7],'',{change:null});
assert.throws(()=>cli('settle','7',id,'declined','It is meant to.'),/The owner was asked about .*--owner/,'fixed does not forget the card');
assert.equal((await review()).outcome,'reviewed');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_a_recheck_after_merging_main_shows_only_the_fixes(self):
        self.journey(r"""
says=()=>({findings:[note()]});
await review();
cli('settle','7','1-'+first.name+'-1','fixed');
const main=commit('main-moved',base,{unrelated:'other\n'});
data.base=main; git('switch','-q','price'); git('merge','-q','--no-edit',main);
fs.writeFileSync(file('price.py'),"print('a b c')\n"); git('commit','-qam','fix'); git('push','-q','origin','price');
data[7]=pin(git('rev-parse','HEAD'));
says=()=>({findings:[note({breaks:'It is still wrong.',serious:true})]});
const fixes=await review();
const {brief}=fixes.agents[0];
const [,from,to]=/ diff ([0-9a-f]{40}) ([0-9a-f]{40})/.exec(brief);
assert.equal(git('diff','--name-only',from,to),'price.py');
assert.match(brief,/Judge only the fixes/); assert(brief.includes('1-'+first.name+'-1: price.py:1 It loses a space.'));
assert.equal(fixes.record.rounds[1].reviewers[0].kind,'fixes');
await reject('',/2-.*-1 is not marked/,[7],'',{change:null});
cli('settle','7','2-'+first.name+'-1','declined','It is right.');
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_a_recheck_that_goes_in_circles_is_told_and_logged_and_stops_nothing(self):
        self.journey(r"""
const circles=run=>run.trace.filter(r=>r.stage==='circles'&&r.outcome!=='ok');
const change=(text,main)=>{
 git('switch','-q','price'); if(main) git('merge','-q','--no-edit',main);
 fs.writeFileSync(file('price.py'),text); git('commit','-qam','again'); git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD'));
};
copy(path.join(repoRoot,'dot_local/bin/executable_agent-check'),path.join(bin,'agent-check'));
let asked=[], score=0.95, status=200;
server.removeAllListeners('request');
server.on('request',(req,res)=>{ let body=''; req.on('data',c=>body+=c); req.on('end',()=>{
 const parsed=JSON.parse(body);
 if(parsed.questions?.repeat) asked.push(parsed);
 res.statusCode=status;
 const ids=Object.keys(parsed.questions||{q1:true});
 res.end(JSON.stringify({model:parsed.model,answers:Object.fromEntries(ids.map(id=>[id,{type:'noul',noul:score}])),usage:{input_tokens:300,output_tokens:0,cost:0.00012}}));
}); });
says=()=>({findings:[note({serious:true})]});
const one=await review();
assert.deepEqual(circles(one),[],'a first review has nothing to compare');
const main=commit('main-moved',base,{unrelated:'from main\n'});
data.base=main; change("print('a b c')\n",main);
cli('settle','7','1-'+first.name+'-1','fixed');
says=()=>({findings:[note({key:'1-'+first.name+'-1',breaks:'It still loses a space.',serious:true})]});
const two=await review();
assert.deepEqual(circles(two).map(r=>[r.outcome,r.source,r.round,r.pr]),[['churn','links',2,7]],JSON.stringify(two.trace));
assert.equal(asked.length,0,'links hit makes zero model calls');
assert.equal(two.outcome,'reviewed');
assert.match(two.sends[0].body,/going in circles: reviewer linked unfixed 1-/);
change("print('a  b')\n"); cli('settle','7','2-'+first.name+'-1','fixed');
says=()=>({findings:[note({breaks:'It still drops the space on another path.',serious:true})]});
const three=await review();
assert.deepEqual(circles(three).map(r=>[r.outcome,r.source,r.round]),[['churn','model',3]],JSON.stringify(three.trace));
assert.equal(asked.length,1,'unlinked round falls back to model');
assert(asked[0].state.text.includes('WORKED EXAMPLES FROM REAL REVIEWS:'));
assert(asked[0].state.text.includes('It still drops the space on another path.'));
assert.deepEqual(Object.keys(asked[0].questions),['repeat']);
assert.match(three.sends.at(-1).body,/going in circles: a mistake from an earlier round survived repair/);
says=()=>({findings:[note({breaks:'Small nit.',serious:false})]});
change("print('a b')\n"); cli('settle','7','3-'+first.name+'-1','fixed');
const four=await review();
assert.deepEqual(circles(four).map(r=>[r.outcome,r.source]),[['progress','none']]);
assert.equal(asked.length,1,'clean round resets without calling model');
assert(!four.sends[0].body.includes('circles'));
says=()=>({findings:[note({breaks:'New bug after clean round.',serious:true})]});
change("print('ab')\n");
const five=await review();
assert.deepEqual(circles(five).map(r=>[r.outcome,r.source]),[['progress','none']]);
assert.equal(asked.length,1,'first failing round after clean round does not call model');
cli('settle','7','5-'+first.name+'-1','fixed');
says=()=>({findings:[note({breaks:'Unlinked follow-up bug.',serious:true})]});
status=402;
change("print('abc')\n");
const six=await review();
assert.equal(six.outcome,'reviewed','empty OpenRouter credit never blocks review');
assert.deepEqual(circles(six).map(r=>[r.outcome,r.source]),[['uncertain','model']]);
assert(cli('circles-grade','7','2','right','Confirmed repeat via link').includes('Links: 1 alerts (1 right, 0 wrong, 0 ungraded)'));
assert(cli('circles-grade','7','3','wrong','Distinct path').includes('Model: 1 alerts (0 right, 1 wrong, 0 ungraded)'));
const gradeRows=log().filter(r=>r.action==='circles-grade');
assert.deepEqual(gradeRows.map(r=>[r.stage,r.outcome,r.source,r.round]),[['result','right','links',2],['result','wrong','model',3]],'grades log under action circles-grade with explicit source');
const counts=JSON.parse(cli('circles-counts','--json'));
assert.deepEqual([counts.total,counts.right,counts.wrong,counts.bySource.links.right,counts.bySource.model.wrong,counts.ungraded],[2,1,1,1,1,0]);
assert.deepEqual(counts.reasons[repo+'#7@3'], {grade:'wrong', reason:'Distinct path'});
assert(cli('circles-counts').includes('#7@3 wrong: Distinct path'));
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
cli('settle','7','6-'+first.name+'-1','fixed');
says=name=>name===first.name?{findings:[note({key:'6-'+first.name+'-1',breaks:'Still unfixed on incomplete round.',serious:true})]}:{fault:'wrong-model'};
// Main moved, so all read again instead of only the one who raised it.
const moved=commit('main-moved-again',data.base,{unrelated:'from main\nagain\n'}); data.base=moved; change("print('abcd')\n",moved);
const partial=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.equal(partial.outcome,'incomplete',JSON.stringify(partial));
assert.deepEqual(circles(partial).map(r=>[r.outcome,r.source]),[['churn','links']],JSON.stringify(partial.trace));
assert.match(partial.sends[0].body,/found 1 serious so far.*going in circles: reviewer linked unfixed 6-/);
assert.match(partial.sends[1].body,/going in circles: reviewer linked unfixed 6-/);
// 3 reviewers: first reports an unrelated serious fault (using tellFirst), second links a fixed finding while third still reads; lead gets immediate circles alert and source=links log.
const third={...seatModels.reviewers[2],name:'third'};
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second,third]);
const baseCalls=asked.length;
const nextRound=partial.record.rounds.length+1;
const prevReply=script.reply; script.together=true;
const waitSend=pred=>new Promise(done=>{ let w; const look=()=>{ if(threadSends().some(pred)) { w?.close(); done(); } }; w=fs.watch(path.dirname(t3SendLog),look); look(); });
let sawEarlyLog=false;
script.reply=(name,opts)=>{
 if(name==='review-'+first.name) return prevReply(name,opts);
 if(name==='review-'+second.name) return waitSend(s=>/found 1 serious so far/.test(s.body)&&!s.body.includes('circles')).then(()=>prevReply(name,opts));
 return waitSend(s=>/says a repair failed: reviewer linked unfixed 6-/.test(s.body)).then(()=>{
  sawEarlyLog=log().some(r=>r.stage==='circles'&&r.outcome==='churn'&&r.source==='links'&&r.round===nextRound);
  return prevReply(name,opts);
 });
};
says=name=>name===first.name?{findings:[note({breaks:'Unrelated serious bug.',serious:true})]}:name===second.name?{findings:[note({key:'6-'+first.name+'-1',breaks:'Second reviewer links failed fix.',serious:true})]}:{fault:'wrong-model'};
change("print('abcde')\n");
const threeWay=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
script.reply=prevReply; script.together=false;
assert.equal(threeWay.outcome,'incomplete',JSON.stringify(threeWay));
assert.equal(sawEarlyLog,true,'source=links row was already written before the third reviewer ended');
assert.equal(asked.length,baseCalls,'links hit never calls the model');
assert.deepEqual(circles(threeWay).map(r=>[r.outcome,r.source,r.round]),[['churn','links',nextRound]],JSON.stringify(threeWay.trace));
assert.equal(threeWay.sends.length,3,JSON.stringify(threeWay.sends));
assert.match(threeWay.sends[0].body,/found 1 serious so far/);
assert(!threeWay.sends[0].body.includes('circles'));
assert.match(threeWay.sends[1].body,/says a repair failed: reviewer linked unfixed 6-.*going in circles: reviewer linked unfixed 6-/);
assert.match(threeWay.sends[2].body,/going in circles: reviewer linked unfixed 6-/);
// Empty round where every reviewer fails before saving any answer does not re-judge the previous round or call the model.
says=()=>({fault:'wrong-model'});
change("print('abcdef')\n");
const emptyRound=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.equal(emptyRound.outcome,'incomplete');
assert.deepEqual(circles(emptyRound),[],'empty round emits no circles alert or model call');
assert.equal(asked.length,baseCalls,'empty round makes zero model calls');
""")

    def test_personal_non_serious_linked_fit_doubt_alerts_early_and_logs_source_links(self):
        self.journey(r"""
const circles=id=>log().filter(r=>r.change_id===id&&r.stage==='circles'&&r.outcome!=='ok');
const change=text=>{ git('switch','-q','price'); fs.writeFileSync(file('price.py'),text); git('commit','-qam','again'); git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD')); };
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
// Both raised one, so both read the repair.
says=()=>({findings:[note({serious:true})]});
flush();
const r1=await going('review',{project:'p',projectPath,repo,pr:7,change_id:'p1',notifyThreadId:'lead-thread'},'p1');
assert.equal(r1.result.outcome,'reviewed',JSON.stringify(r1.result));
saveRecord(R.addMark(R.addMark(readRecord(repo,7),'1-'+first.name+'-1',mark('fixed')),'1-'+second.name+'-1',mark('fixed')));
says=name=>name===first.name?{findings:[],fits:false,fitsReason:'1-'+first.name+'-1: still does not fit'}:{fault:'wrong-model'};
change("print('ab')\n");
flush(); fs.rmSync(t3SendLog,{force:true});
const r2=await going('review',{project:'p',projectPath,repo,pr:7,change_id:'p2',notifyThreadId:'lead-thread'},'p2');
const sent=threadSends();
assert.equal(r2.result.outcome,'incomplete',JSON.stringify(r2.result));
assert.deepEqual(circles('p2').map(r=>[r.outcome,r.source]),[['churn','links']],JSON.stringify(circles('p2')));
assert.equal(sent.length,2,JSON.stringify(sent));
assert.match(sent[0].body,/says a repair failed: reviewer linked unfixed 1-.*going in circles: reviewer linked unfixed 1-/);
assert.match(sent[1].body,/going in circles: reviewer linked unfixed 1-/);
""",repo='cartwmic/scratch')

    def test_a_changed_request_does_not_reset_the_comparison_and_a_lost_version_does_not_stop_it(self):
        self.journey(r"""
const circles=run=>run.trace.filter(r=>r.stage==='circles'&&r.outcome!=='ok').map(r=>[r.outcome,r.source]);
const change=text=>{ git('switch','-q','price'); fs.writeFileSync(file('price.py'),text); git('commit','-qam','again'); git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD')); };
copy(path.join(repoRoot,'dot_local/bin/executable_agent-check'),path.join(bin,'agent-check'));
server.removeAllListeners('request');
server.on('request',(req,res)=>{ let body=''; req.on('data',c=>body+=c); req.on('end',()=>{
 const parsed=JSON.parse(body), ids=Object.keys(parsed.questions||{q1:true});
 res.end(JSON.stringify({model:parsed.model,answers:Object.fromEntries(ids.map(id=>[id,{type:'noul',noul:0.95}])),usage:{input_tokens:200,output_tokens:0,cost:0.0001}}));
}); });
says=()=>({findings:[note({serious:true})]});
await review();
const records=recordDir(7);
const edit=fn=>{ for(const name of fs.readdirSync(records,{recursive:true}).filter(n=>n.endsWith('.json'))) { const at=path.join(records,name), entry=JSON.parse(fs.readFileSync(at,'utf8')); if(entry.type==='round') { fn(entry); fs.writeFileSync(at,JSON.stringify(entry)); } } };
edit(entry=>{ entry.head='0'.repeat(40); });
change("print('a b c')\n");
assert.deepEqual(circles(await review()),[['churn','model']],'works without old git objects');
edit(entry=>{ entry.intent='0'.repeat(64); });
change("print('a b')\n");
const afterRewrite=await review();
assert.equal(afterRewrite.outcome,'reviewed');
assert.deepEqual(circles(afterRewrite),[['churn','model']],'rewriting the request does not reset the episode');
""")

    def test_a_clean_merge_of_main_does_not_count_as_a_round_without_findings(self):
        self.journey(r"""
const circles=run=>run.trace.filter(r=>r.stage==='circles'&&r.outcome!=='ok').map(r=>[r.outcome,r.source]);
const push=()=>{ git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD')); };
copy(path.join(repoRoot,'dot_local/bin/executable_agent-check'),path.join(bin,'agent-check'));
server.removeAllListeners('request');
server.on('request',(req,res)=>{ let body=''; req.on('data',c=>body+=c); req.on('end',()=>{
 const parsed=JSON.parse(body), ids=Object.keys(parsed.questions||{q1:true});
 res.end(JSON.stringify({model:parsed.model,answers:Object.fromEntries(ids.map(id=>[id,{type:'noul',noul:0.1}])),usage:{input_tokens:200,output_tokens:0,cost:0.0001}}));
}); });
says=()=>({findings:[note({serious:true}),note({breaks:'Another.',serious:true})]});
await review();
data.base=commit('main-moved',base,{unrelated:'from main\n'});
git('switch','-q','price'); git('merge','-q','--no-edit',data.base); push();
assert.deepEqual(circles(await review()),[],'nobody read the merge');
fs.writeFileSync(file('price.py'),"print('a b c')\n"); git('commit','-qam','again'); push();
says=()=>({findings:[note({breaks:'It adds a space.',serious:true})]});
assert.deepEqual(circles(await review()),[['progress','model']]);
""")

    def test_a_clean_merge_of_main_asks_nobody_and_a_conflict_does(self):
        self.journey(r"""
let main=base;
// main changes one file and the author merges it in, resolving a conflict with `resolved`.
const mergeMain=(files,resolved)=>{
 main=commit('main-'+main.slice(0,9),main,files);
 data.base=main; git('switch','-q','price');
 try { git('merge','-q','--no-edit',main); assert(!resolved); }
 catch(error) { if(!resolved) throw error; fs.writeFileSync(file('price.py'),resolved); git('commit','-qam','resolve'); }
 git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD'));
};
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
says=name=>name===second.name?{fault:'wrong-model'}:{findings:[note({serious:true})],fits:false,fitsReason:'It drops line 2.'};
await review();
mergeMain({unrelated:'one\n'});
const unfinished=await review();
assert.deepEqual(unfinished.agents.map(c=>c.name),['review-'+second.name],'a reviewer that never finished still has to');
assert.match(unfinished.agents[0].brief,/Answer in this order/);
assert.equal(unfinished.outcome,'incomplete');
says=()=>({});
await review();
mergeMain({unrelated:'two\n'});
const clean=await review();
assert.equal(clean.agents.length,0); assert.equal(clean.outcome,'reviewed');
assert(clean.record.rounds.at(-1).reviewers.every(x=>!x.checks?.length));
same(clean.record.rounds.at(-1).reviewers.map(x=>[x.kind,x.fits]),[['unchanged',false],['unchanged',true]]);
same(clean.trace.filter(r=>r.outcome==='unchanged').map(r=>r.reason),Array(2).fill('nothing changed since this reviewer last finished'));
await reject('',/1-.*-1 is not marked/,[7],'',{change:null});
cli('settle','7','1-'+first.name+'-1','declined','It is right.');
const left=await reject('',/not complete/,[7],'',{change:null});
assert(left.summary.includes('#7: '+openDoubt(doubt(first),'It drops line 2.')+'. '),'one doubt, however often nothing changed: '+left.summary);
mergeMain({'price.py':"print('main')\n"},"print('both')\n");
const conflict=await review();
assert.equal(conflict.agents.length,2);
const [,from,to]=/ diff ([0-9a-f]{40}) ([0-9a-f]{40})/.exec(conflict.agents[0].brief);
same([from,to],[main,data[7].head.sha],'after a conflict both read the whole PR');
for(const {brief} of conflict.agents) assert.match(brief,/Main was merged in since then with a conflict, so read the whole diff\./);
assert.match(conflict.agents.map(c=>c.brief).join('\n'),/Last time you said it does not fit: It drops line 2\./);
""")

    def test_a_merge_of_main_counts_as_a_change_unless_git_made_it_alone(self):
        self.journey(MERGES + r"""
flush();
const {landIo}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
const io=landIo({repo,projectPath});
const got={};
for(const name of Object.keys(merges)){
 const {main,last,now}=mergedAs(name);
 const {from,conflict,same}=await io.diffSince({fork:main,head:now},last);
 assert.equal(conflict,from===main,name);
 got[name]=same?'nobody':conflict?'whole':'fixes';
}
same(got,Object.fromEntries(Object.entries(merges).map(([name,row])=>[name,row[3]])),'who reads what');
same(await io.diffSince({fork:shared,head},'f'.repeat(40)),{from:shared,conflict:true,same:false},'git does not have the commit reviewed last');
same(await io.diffSince({fork:base,head}),{from:base,conflict:false,same:false},'never reviewed');
""")

    def test_after_a_conflict_the_whole_pr_is_reviewed(self):
        self.journey(MERGES + r"""
const got={}, names=['main deleted it, kept',"PR deleted it, main's taken back",'PR renamed it, main deleted it',"main's side"];
for(const name of names){
 const {main,last,now}=mergedAs(name);
 fs.rmSync(recordDir(7),{recursive:true,force:true});
 data.base=shared; data[7]=pin(last);
 assert.equal((await review()).agents.length,2,name);
 data.base=main; data[7]=pin(now);
 const {agents,outcome}=await review(), brief=agents[0]?.brief;
 assert.equal(outcome,'reviewed',name);
 got[name]=!brief?'nobody':brief.includes(' diff '+main+' '+now)&&/with a conflict, so read the whole diff\./.test(brief)?'whole':'fixes';
}
same(got,Object.fromEntries(names.map(name=>[name,'whole'])),'who reads what');
assert.equal(git('diff',data.base,data[7].head.sha),'',"with main's side nothing is left of the PR");
""")

    def test_an_answer_stays_with_the_head_it_was_asked_about(self):
        self.journey(r"""
await review();
const other=commit('other-head',head,{'price.py':"print('a  b')\n"});
const dropped=new RegExp('answer of '+first.name+' was dropped, because the review of '+head.slice(0,9)+' it was for is gone');
for(const replace of [()=>{},r=>saveRecord({...r,rounds:[{...r.rounds[0],head:other}]})]){
 fs.rmSync(recordDir(7),{recursive:true});
 says=()=>{ const r=readRecord(repo,7); fs.rmSync(recordDir(7),{recursive:true}); replace(r); return {findings:[note()]}; };
 const gone=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
 assert.equal(gone.outcome,'incomplete');
 same(gone.record?.findings??[],[]);
 assert.match(gone.sends[0].body,dropped);
 assert(gone.trace.some(r=>r.outcome==='refused'&&dropped.test(r.reason)));
}
""")

    def test_one_run_at_a_time_has_a_pr(self):
        self.journey(r"""
const id='1-'+first.name+'-1';
const nothing=()=>assert(!calls().some(args=>['merge','create'].includes(args[1])||args[1]?.includes('/statuses/')),JSON.stringify(calls()));
const refused=async match=>{
 const before=fs.readdirSync(recordDir(7)).length;
 const again=await review();
 assert.equal(again.outcome,'refused'); assert.match(again.summary,match); assert.equal(again.agents.length,0);
 await reject('',match,[7],'',{change:null}); nothing();
 fs.rmSync(file('decision'),{force:true});
 assert.throws(()=>cli('settle','7',id,'declined','It is meant to.','--owner','--question','Keep this behavior?','--approve','Merge now','--reject','Hold and fix','--happened','2026-01-02 Reviewer flagged this.','--today','Awaits your decision.'),match);
 assert(!fs.existsSync(file('decision')),'no card for a mark that is not saved');
 assert.equal(fs.readdirSync(recordDir(7)).length,before,'nothing was saved');
};
says=()=>({findings:[note()]});
await review();
// A review has it.
data[7]=pin(commit('newer',head,{'price.py':"print('a  b')\n"}));
const reading=await stopAt('review-'+first.name,'review');
const has=run=>new RegExp('Run '+run.id+' has #7\\. Try again when it ends: t3 workflow show '+run.id);
await refused(has(reading));
// T3 does not know the run.
t3Runs({[reading.id]:null});
await refused(new RegExp('T3 cannot say whether run '+reading.id+' has ended'));
// A batch that cannot have one of its PRs merges the other.
t3Runs({[reading.id]:{status:'running'}});
await reject('',/#8: there is no review/,[8],'',{change:null});
assert.throws(()=>cli('settle','8'),/There is no review of #8/);
reviewed(8);
const without=await land('',[8,7],'',{change:null});
assert.equal(without.outcome,'merged',JSON.stringify(without)); assert.match(without.summary,has(reading)); same(without.trace.at(-1).prs,[8]);
assert.equal(readRecord(repo,7).lock,reading.id,'the review keeps it');
says=()=>({});
assert.equal((await resume(reading)).outcome,'reviewed');
t3Runs({});
cli('settle','7',id,'declined','It is meant to.');
// A run takes it while the owner's card for a mark opens.
const lock=path.join(recordDir(7),fs.readdirSync(recordDir(7)).length+1+'.json');
fs.mkdirSync(path.join(bin,'t3-aside')); fs.renameSync(path.join(bin,'t3'),path.join(bin,'t3-aside','t3'));
fs.writeFileSync(path.join(bin,'t3'),'#!/bin/sh\n[ "$3" = decision ] && echo \'{"type":"lock","run":"other"}\' >'+lock+'\nexec '+path.join(bin,'t3-aside/t3')+' "$@"\n',{mode:0o755});
t3Runs({other:{status:'running'}});
assert.throws(()=>cli('settle','7',id,'declined','It is right.','--owner','--question','Keep this behavior?','--approve','Merge now','--reject','Hold and fix','--happened','2026-01-02 Reviewer flagged this.','--today','Awaits your decision.'),/Run other has #7/);
assert.equal(readRecord(repo,7).marks[id].reason,'It is meant to.');
fs.renameSync(path.join(bin,'t3-aside','t3'),path.join(bin,'t3')); t3Runs({});
// A merge has it, from before it reads the review.
const merging=await stopAt('full-ci','land');
await refused(has(merging));
const done=(await merging.answer()).result;
assert.equal(done.outcome,'merged',JSON.stringify(done));
""")

    def test_two_runs_that_take_a_pr_at_once(self):
        self.journey(r"""
flush();
const {landIo}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
const io=landIo({repo,projectPath});
t3Runs({a:{status:'running'},b:{status:'running'}});
const race=async()=>(await Promise.allSettled([io.take(7,'a'),io.take(7,'b')])).map(x=>x.reason?.message.replace(/ Try.*/,'')??'has it');
same(await race(),['has it','Run a has #7.']);
fs.rmSync(recordDir(7),{recursive:true});
// Both find the same ended run and ask T3 about it before either takes over.
addEntry(repo,7,()=>({type:'lock',run:'old'}));
const got=await race();
assert.equal(got.filter(x=>x==='has it').length,1,JSON.stringify(got));
assert.equal(readRecord(repo,7).lock,got[0]==='has it'?'a':'b');
assert.equal(fs.readdirSync(recordDir(7)).length,2);
""")

    def test_a_run_that_stopped_does_not_keep_its_pr(self):
        self.journey(r"""
const lost=/This run no longer has #7: another run took it, or a finding was marked/;
const cutOff=/^Interrupted\. No merge is on record\. Check GitHub, then run land again$/;
for(const [state,at] of [[ended,'compose'],[crashed,'publish-status'],[retired,'merge']]){
 fs.rmSync(path.join(dir,'reviews'),{recursive:true,force:true});
 // A review stops while a reviewer answers. Its round alone is not a review.
 const half=await stopAt('review-'+first.name,'review');
 t3Runs({[half.id]:state});
 await reject('',new RegExp(first.name+' has not finished'),[7],'',{change:null});
 says=()=>({});
 assert.equal((await review()).outcome,'reviewed');
 // T3 lets the old run go on. Its answer is not saved, so it cannot stop the merge.
 says=()=>({findings:[note()]});
 if(state===crashed) t3Runs({[half.id]:{status:'running'}});
 const late=await resume(half);
 assert(late.trace.some(r=>r.step==='record-'+first.name&&(state===crashed?lost:/T3 ended or paused this run/).test(r.reason)),JSON.stringify(late));
 same(readRecord(repo,7).findings,[]);
 // A merge that stops before its last steps does not keep the PR either.
 const stuck=await stopAt(at,'land');
 t3Runs({[stuck.id]:state});
 const next=await land('',[7],'',{change:null});
 assert.equal(next.outcome,'merged',JSON.stringify(next));
 // Tried again after the PR merged: nothing is sent to GitHub and Main hears of one merge.
 const retry=await resume(stuck);
 assert.equal(retry.outcome,'refused'); assert.match(retry.summary,cutOff);
 assert(!calls().some(args=>args[0]==='pr'||args[1]?.includes('/statuses/')),at+JSON.stringify(calls()));
 assert(!retry.sends.some(sent=>/^Merged/.test(sent.body)));
}
// A batch that lost one PR opens no integration PR.
reviewed(8);
const batch=await stopAt('integration','land',[7,8]);
t3Runs({[batch.id]:crashed});
assert.equal((await land('',[8],'',{change:null})).outcome,'merged');
assert.match((await resume(batch)).summary,cutOff);
assert(!calls().some(args=>args[1]==='create'));
assert.equal(git('ls-remote','origin','refs/heads/land/*'),'','the branch it left is gone');
// A mark made while a merge stood still was not there when it checked.
reviewed(7,marked('declined'));
const stood=await stopAt('merge','land');
t3Runs({[stood.id]:crashed});
cli('settle','7','1-'+first.name+'-1','fixed');
t3Runs({[stood.id]:{status:'running'}});
assert.match((await stood.answer()).result.summary,lost);
assert(!calls().some(args=>args[1]==='merge'));
""")

    def test_the_merge_asks_last_whether_it_still_has_the_pr(self):
        self.journey(r"""
assert.equal((await land()).outcome,'merged');
const before=calls().slice(0,calls().findIndex(c=>c[1]==='merge'));
const last=text=>before.findLastIndex(c=>c.some(arg=>new RegExp(text).test(arg)));
const order=['/check-runs','/statuses/'+head,'/pulls/7$','/issues/7/','/commits/main$'].map(last);
same(order,[...order].sort((a,b)=>a-b),'status, head and text, comments, main');
assert.equal(before.at(-1)[1],'show','nothing comes between this question to T3 and the merge');
// main moves after the tests passed.
reviewed(7);
const slow=await stopAt('publish-status','land');
github(all=>all.base=member);
assert.match((await slow.answer()).result.summary,/^main moved\. Restart land/);
assert(!calls().some(c=>c[1]==='merge'));
""")

    def test_a_run_that_lost_its_pr_never_says_it_sent_a_merge(self):
        self.journey(r"""
// While T3 answers, another run takes the PR, or the record breaks.
// Then nothing was sent, and the notice says to try again.
for(const [entry,why] of [['{"type":"lock","run":"other"}',/no longer has #7/],['{"type":',/4\.json cannot be read/]]){
 Object.assign(data,{take:path.join(recordDir(7),'4.json'),entry});
 const result=await reject('taken',why);
 assert(fs.existsSync(data.take));
 assert.equal(result.trace.find(r=>r.stage==='result').failed_stage,'merge');
 assert.match(result.sends[0].body,/Next: inspect refusal\/error and retry land/);
 assert(!result.trace.some(r=>r.outcome==='sending'));
}
""")

    def test_a_run_must_go_on_and_have_every_pr(self):
        self.journey(r"""
flush();
const {landIo}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
const io=landIo({repo,projectPath}), asked=()=>io.mustHave([7,8],'mine').then(()=>'yes',error=>error.message);
t3Runs({mine:{status:'running'},other:{status:'running'}});
for(const pr of [7,8]) await io.take(pr,'mine');
assert.equal(await asked(),'yes');
for(const state of [ended,crashed,retired]){ t3Runs({mine:state}); assert.match(await asked(),/T3 ended or paused this run/); }
t3Runs({mine:null}); assert.match(await asked(),/T3 cannot say whether run mine has ended/);
t3Runs({other:{status:'running'}}); await io.take(8,'other');
t3Runs({mine:{status:'running'}}); assert.match(await asked(),/no longer has #8/);
""")

    def test_a_run_that_ended_or_lost_its_pr_publishes_no_status(self):
        self.journey(r"""
const sent=()=>calls().filter(c=>c.includes('context=land/reviewed')).length;
for(const at of ['last-pin','full-ci']) for(const [state,back,why] of [[ended,ended,/T3 ended or paused this run/],[crashed,{status:'running'},/no longer has #7/]]){
 reviewed(7,marked('declined',{},{serious:true}));
 const run=await stopAt(at,'land'), before=sent();
 t3Runs({[run.id]:state});
 assert.match(cli('settle','7','1-'+first.name+'-1','fixed'),/marked fixed but not rechecked/);
 t3Runs({[run.id]:back});
 const {result}=await run.answer();
 assert.equal(sent(),before,at+': the review is not complete any more');
 assert.match(result.summary,why);
}
""")

    def test_what_changes_after_the_checks_is_seen_before_the_merge(self):
        self.journey(r"""
const device={answer:{answeredBy:'client',answeredBySession:'device',ownerMessage:undefined}};
const signedOut=when=>sql("DROP VIEW auth_sessions; CREATE VIEW auth_sessions AS SELECT 'device' session_id,'mobile' client_device_type,"+when+' revoked_at;');
const got={};
const stopped=async(name,change)=>{
 const run=await stopAt('publish-status','land');
 change();
 const {result}=await run.answer();
 got[name]=calls().some(c=>c[1]==='merge')?'merged':result.summary;
};
reviewed(7);
await stopped('Remaining: added',()=>github(all=>all[7].body+='\nRemaining: the second half'));
reviewed(7);
await stopped('new title',()=>github(all=>all[7].title='Later title'));
// The device that approved a risk, and then the one that approved the work, is signed out.
reviewed(7,marked('follow-up',{card:'risk'},{serious:true}));
decision('risk',R.markQuestion(readRecord(repo,7),'1-'+first.name+'-1',mark('follow-up')),'approve',null,'',device);
await stopped('risk approval gone',()=>signedOut("'now'"));
signedOut('NULL'); reviewed(7);
decision('direct',question(record),'approve',null,'',device);
fs.writeFileSync(saved,JSON.stringify({...record,card:'direct'}));
await stopped('work approval gone',()=>signedOut("'now'"));
const gone='Use the owner card or a verified Main relay';
same(got,{'Remaining: added':'PR changed. Restart land 7','new title':'PR changed. Restart land 7',
 'risk approval gone':'The review is not complete. #7: 1-'+first.name+'-1: '+gone+'. See change settle <pr>, or run change review <pr>.','work approval gone':gone},'after the checks');
""")

    def test_a_comment_just_before_the_merge_stops_it(self):
        self.journey(r"""
// The owner writes on one PR, or its comments cannot be read, after everything else was checked again.
for(const [prs,on] of [[[7],7],[[7,8],9],[[7],null]]){
 for(const pr of prs) reviewed(pr);
 const run=await stopAt('last-look','land',prs);
 github(all=>{ if(on) Object.assign(all,{commentsOn:on,comments:[{id:4,body:'please stop',user:{login:repo.split('/')[0]}}]}); else all.fault='threads-unreadable'; });
 fs.rmSync(t3SendLog,{force:true});
 const {result}=await run.answer();
 assert.equal(result.outcome,'refused',prs+' '+on);
 assert.match(result.summary,new RegExp("^The owner's comments are open or could not be read\\..*#"+(on??7)+' '));
 assert(!calls().some(c=>c[1]==='merge'));
 assert(log().some(r=>r.run===run.id&&r.step==='merge'&&r.outcome==='refused'),'the last look saw it');
 assert(!log().some(r=>r.run===run.id&&r.outcome==='sending'));
 assert.equal(threadSends().length,1); assert.match(threadSends()[0].body,/inspect refusal\/error and retry land/);
 assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
}
// In a batch the PR they wrote on comes out, and the other one merges.
for(const on of [7,8]){
 reviewed(7); reviewed(8);
 const run=await stopAt('last-look','land',[7,8]);
 github(all=>Object.assign(all,{commentsOn:on,comments:[{id:4,body:'please stop',user:{login:repo.split('/')[0]}}]}));
 const {result}=await run.answer();
 assert.equal(result.outcome,'merged',JSON.stringify(result)); assert.match(result.summary,new RegExp("Left out: #"+on+": The owner's comments are open"));
 same(log().filter(r=>r.run===run.id&&r.outcome==='merged').map(r=>r.prs),[[15-on]]);
}
""")

    def test_an_override_taken_back_before_the_merge_stops_it(self):
        self.journey(r"""
const target=repo+'#7@'+head;
decision('right',{key:'land-override:'+target,decision:'Override review for '+target+'?',choices:['override','hold']},'override',null,'incident',
 {answer:{answeredBy:'client',answeredBySession:'device',ownerMessage:undefined}});
const view=rows=>sql('DROP VIEW IF EXISTS auth_sessions;'+(rows?"CREATE VIEW auth_sessions AS SELECT 'device' session_id,'mobile' client_device_type,"+rows+' revoked_at;':''));
// The device that approved it is signed out, or nobody can say.
for(const [rows,why] of [["'now'",/Use the owner card/],['',/land-evidence|python3/]]){
 view('NULL');
 const run=await stopAt('full-ci','land',[7],{override:'right'});
 view(rows);
 const {result}=await run.answer();
 assert.equal(result.outcome,'refused'); assert.match(result.summary,why);
 assert(!calls().some(c=>c[1]==='merge'));
 assert(!log().some(r=>r.run===run.id&&r.outcome==='sending'));
}
// Signed out after the merge was sent: it merged, and the owner hears that it was their override.
view('NULL');
const sent=await stopAt('sent','land',[7],{override:'right'});
view("'now'");
const retry=await resume(sent);
assert.equal(retry.outcome,'merged',JSON.stringify(retry));
assert.match(retry.sends[0].body,/by the owner's override\.$/); assert.equal(retry.trace.at(-1).action,'owner-override');
""")

    def test_a_run_that_ends_right_after_its_merge_says_so_once(self):
        self.journey(r"""
const half=/ended: (cancelled|failed|refused)\.\nSummary: .*Merged, but the last steps did not all run\. Check the Plane item\. Tell the Coordinator what is left open and how many doubts are solved, and first each serious finding .*, except a doubt that its reviewer took back or said again later\. /;
const end=async(run,how='cancelled')=>{ t3Runs({[run.id]:ended}); await endOfRun('land',run.payload,how,run.id); };
const fresh=()=>fs.rmSync(t3SendLog,{force:true});
for(const at of ['serious-declined','plane-AGENT-467','tell-coordinator']) for(const how of ['cancelled','failed']){
 reviewed(7); fresh();
 const run=await stopAt(at,'land');
 await end(run,how); await end(run,how);
 assert.equal(threadSends().length,1,at); assert.equal(threadSends()[0].thread,'lead-thread'); assert.match(threadSends()[0].body,half);
 assert.equal(log().findLast(r=>r.action==='end-notice').merged,true);
}
// Everyone has the message: nothing is added.
reviewed(7); fresh();
const told=await stopAt('receipt','land');
await end(told);
assert.equal(threadSends().length,1); assert.match(threadSends()[0].body,/^Merged Price/);
// Nor when the run is cancelled after its very last step.
const whole=await land(); fresh();
await end({payload:{...told.payload,change_id:whole.trace[0].change_id},id:whole.trace[0].run});
assert.equal(threadSends().length,0);
// One of them could not be told, so the starter is.
for(const thread of ['coord-thread',mainThread]){
 reviewed(7,marked('declined',{},{serious:true})); setSendMode('not '+thread);
 const silent=await stopAt('receipt','land');
 setSendMode('ok'); fresh();
 await end(silent);
 assert.equal(threadSends().length,1); assert.match(threadSends()[0].body,half);
}
// The Coordinator has its message and the one to Main is still to be sent.
reviewed(7,marked('declined',{},{serious:true}));
const between=await stopAt('tell-main-serious','land'); fresh();
await end(between);
assert.equal(threadSends().length,1); assert.match(threadSends()[0].body,half);
// T3 stopped after the merge was read back, and GitHub is silent afterwards. A cancel on top adds nothing.
process.env.MERGE_GATE_READBACK_MS='1';
reviewed(7);
const killed=await stopAt('serious-declined','land');
github(all=>all.fault='down');
const retry=await resume({...killed,journal:{}});
assert.equal(retry.outcome,'refused'); assert.equal(retry.sends.length,1); assert.match(retry.sends[0].body,half);
assert.doesNotMatch(retry.sends[0].body,/not known|unknown|retry land/);
await end(killed); assert.equal(threadSends().length,1);
// T3 stopped while the merge was sent, and the run is cancelled before anyone could ask GitHub.
data.fault=''; reviewed(7); fresh();
await end(await stopAt('sent','land'));
assert.equal(threadSends().length,1); assert.match(threadSends()[0].body,/merge status unknown \(the merge was sent\).*check GitHub/);
""")

    def test_after_a_stop_the_last_steps_use_the_pr_as_it_was_sent(self):
        self.journey(r"""
data[7].body+='\nRemaining: the second half';
reviewed(7,marked('declined',{},{serious:true})); reviewed(8);
const run=await stopAt('sent','land',[7,8]);
github(all=>{ all[7].body=all[7].body.split('\nRemaining:')[0]; all[7].title='Later title'; all[7].head.sha=member; });
fs.rmSync(file('plane'),{force:true});
const retry=await resume(run);
assert.equal(retry.outcome,'merged',JSON.stringify(retry));
same(plane().map(r=>[r[0],r[3]]),[['comment','-'],['transition','In Progress']]);
assert.match(plane()[0].at(-1),/Remaining: the second half/);
assert.match(retry.sends[0].body,/^Merged Price https/);
assert.equal(retry.trace.find(r=>r.action==='serious-declined').head,head);
// A log row from before there was a note.
reviewed(7);
const old=await stopAt('sent','land');
const actions=path.join(dir,'actions.jsonl');
fs.writeFileSync(actions,log().map(row=>{ if(row.run===old.id) delete row.pins; return JSON.stringify(row)+'\n'; }).join(''));
fs.rmSync(file('plane'),{force:true});
const without=await resume(old);
assert.equal(without.outcome,'refused'); assert.match(without.summary,/^Interrupted\. It merged as [0-9a-f]{40}, but the log does not say what was in it\. Check GitHub/);
assert.equal(without.sends.length,1); assert.match(without.sends[0].body,/check GitHub/); same(plane(),[]);
""")

    def test_after_a_stop_one_failed_read_skips_nothing(self):
        self.journey(r"""
process.env.MERGE_GATE_MERGE_RETRY_MS='1';
for(let nth=1;;nth++){
 reviewed(7); fs.rmSync(file('plane'),{force:true});
 const run=await stopAt('sent','land');
 github(all=>all.failRead=nth);
 const retry=await resume(run);
 assert.equal(retry.outcome,'merged',nth+JSON.stringify(retry));
 assert.equal(retry.sends.length,1); assert.match(retry.sends[0].body,/^Merged Price/);
 assert.equal(plane().length,2);
 if(calls().filter(c=>c[0]==='api').length<nth) break;
 assert(nth<9);
}
""")

    def test_a_run_that_started_once_never_starts_again(self):
        self.journey(r"""
const cutOff=/^Interrupted\. No merge is on record\. Check GitHub, then run land again$/;
// Killed before it took the PR: at its first call, and while it asks about the run that had the PR.
for(const at of ['start','taking']){
 reviewed(7); addEntry(repo,7,()=>({type:'lock',run:'previous'}));
 const run=await stopAt(at,'land');
 assert.equal(readRecord(repo,7).lock,'previous');
 const retry=await resume(run);
 assert.equal(retry.outcome,'refused',at); assert.match(retry.summary,cutOff);
 assert(!calls().some(c=>c[0]==='pr'||c[1]?.includes('/statuses/')));
 assert.equal(retry.sends.length,1); assert.match(retry.sends[0].body,/retry land/);
 assert.equal((await land('',[7],'',{change:null})).outcome,'merged','the PR is free');
 assert.match(lastStep(),/^running land attempt-/);
}
// T3 also tries a step again when it threw. Here the log could not be written for a while.
reviewed(7);
const run=await stopAt('full-ci','land');
const actions=path.join(dir,'actions.jsonl');
fs.renameSync(actions,actions+'-aside'); fs.mkdirSync(actions);
await assert.rejects(run.answer()); assert(!calls().some(c=>c[1]==='merge'));
fs.rmdirSync(actions); fs.renameSync(actions+'-aside',actions);
t3Runs({[run.id]:crashed});
const retry=await resume(run);
assert.match(retry.summary,cutOff); assert.equal(retry.sends.length,1);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_serious_findings_come_first_whatever_was_decided(self):
        self.journey(r"""
reviewed(7,marked('declined')); reviewed(8,marked('follow-up',{card:'risk'},{serious:true,breaks:'Data loss.'}));
decision('risk',R.markQuestion(readRecord(repo,8),'1-'+first.name+'-1',mark('follow-up')),'approve','yes');
const result=await land('',[7,8],'',{change:null});
assert.equal(result.outcome,'merged',JSON.stringify(result));
assert.match(result.sends[0].body,/\nFindings for a follow-up:\n#8 \(serious\): Data loss\. .*\nFindings left as they are:\n#7: It loses a space\. .*$/);
""")

    def test_a_cancelled_run_saves_and_merges_nothing(self):
        self.journey(r"""
// T3 lets the step of a cancelled run go on to its end.
reviewed(7);
for(const at of ['full-ci','merge']) for(const state of [ended,crashed,retired]){
 const run=await stopAt(at,'land');
 t3Runs({[run.id]:state});
 const {result}=await run.answer();
 assert.match(result.summary,/T3 ended or paused this run/);
 assert(!calls().some(c=>c[1]==='merge'));
}
t3Runs({});
says=()=>{ t3Runs({['review-'+seq]:ended}); return {findings:[note()]}; };
const cancelled=await review();
assert.equal(cancelled.agents.length,0,'the finished answer still counts');
fs.rmSync(recordDir(7),{recursive:true});
const late=await review();
assert.equal(late.outcome,'incomplete'); same(late.record.findings,[]);
assert(late.trace.some(r=>r.step==='record-'+first.name&&/T3 ended or paused this run/.test(r.reason)));
// The same when nothing changed and no reviewer is asked.
reviewed(7);
const main=commit('main-moved',base,{unrelated:'other\n'});
data.base=main; git('switch','-q','price'); git('merge','-q','--no-edit',main); git('push','-q','origin','price'); data[7]=pin(git('rev-parse','HEAD'));
t3Runs({['review-'+(seq+1)]:ended});
const unchanged=await review();
assert.equal(unchanged.outcome,'refused'); same(unchanged.record.rounds.at(-1).reviewers,[]);
""")

    def test_land_merges_only_the_head_it_was_started_for(self):
        self.journey(r"""
await reject('',/#7 has another head than when land was started/,[7],'',{heads:[member]});
assert.equal(readRecord(repo,7).lock,undefined);
reviewed(8);
const one=await land('',[7,8],'',{heads:[head,head]});
assert.equal(one.outcome,'merged',JSON.stringify(one)); assert.match(one.summary,/Left out: #8: #8 has another head/);
""")

    def test_a_run_that_was_cut_off_does_no_work_twice(self):
        self.journey(r"""
const cutOff=/^Interrupted\. No merge is on record\. Check GitHub, then run land again$/;
const none=()=>assert(!calls().some(c=>['merge','create'].includes(c[1])||c[1]?.includes('/statuses/')),JSON.stringify(calls()));
// The owner writes while the run stands still, at each place where it can.
for(const at of ['load','compose','full-ci','publish-status','merge']){
 reviewed(7);
 const run=await stopAt(at,'land');
 github(all=>all.comments=[{id:4,body:'please stop',user:{login:repo.split('/')[0]}}]);
 const retry=await resume(run);
 assert.equal(retry.outcome,'refused'); assert.match(retry.summary,cutOff); none();
 assert.match(retry.sends[0].body,/Interrupted.*retry land/); assert.equal(retry.sends[0].thread,'lead-thread');
}
// Stopped after it took the PR. A newer head is reviewed meanwhile.
reviewed(7);
const old=await stopAt('load','land');
assert.equal(readRecord(repo,7).lock,old.id);
t3Runs({[old.id]:crashed});
data[7]=pin(commit('newer',head,{'price.py':"print('new work')\n"}));
assert.equal((await review()).outcome,'reviewed');
const lock=readRecord(repo,7).lock;
assert.match((await resume(old)).summary,cutOff); none();
assert.equal(readRecord(repo,7).lock,lock,'it does not take the PR back');
// Stopped between the first and the second PR of a batch. A new land takes both.
t3Runs({}); addEntry(repo,7,()=>({type:'mark',id:'x',mark:mark('fixed')})); reviewed(7); reviewed(8);
addEntry(repo,8,()=>({type:'lock',run:'old'}));
const batch=await stopAt('taking','land',[7,8]);
same([7,8].map(pr=>readRecord(repo,pr).lock),[batch.id,'old']);
assert.match((await resume(batch)).summary,cutOff); none();
assert.equal((await land('',[7,8],'',{change:null})).outcome,'merged');
""")

    def test_a_review_that_was_cut_off_goes_on_only_with_its_pr(self):
        self.journey(r"""
const run=await stopAt('review-'+first.name,'review');
delete run.journal.load;
assert.equal((await resume(run)).outcome,'reviewed','nobody else took it');
fs.rmSync(recordDir(7),{recursive:true});
const late=await stopAt('review-'+first.name,'review');
delete late.journal.load;
t3Runs({[late.id]:crashed});
const next=await review();
t3Runs({[late.id]:{status:'running'}});
const retry=await resume(late);
assert.equal(retry.outcome,'refused'); assert.match(retry.summary,/no longer has #7/);
assert.equal(readRecord(repo,7).lock,'review-'+seq);
""")

    def test_a_merge_that_was_cut_off_is_told_once(self):
        self.journey(r"""
const id='1-'+first.name+'-1';
const told=/Merged Price .*\nFindings left as they are:\n#7 \(serious\): It loses a space\. \(It is meant to\.\)$/;
// T3 stops right after the merge was sent. The lead marks the finding before the run is tried again.
reviewed(7,marked('declined',{},{serious:true}));
const run=await stopAt('sent','land');
t3Runs({[run.id]:crashed}); cli('settle','7',id,'fixed'); t3Runs({[run.id]:{status:'running'}});
const retry=await resume(run);
assert.equal(retry.outcome,'merged',JSON.stringify(retry));
assert(!calls().some(c=>c[1]==='merge'));
same(retry.sends.map(s=>s.thread),['coord-thread',mainThread]); for(const {body} of retry.sends) assert.match(body,told);
assert.equal(retry.trace.filter(r=>r.action==='serious-declined').length,1);
const row=retry.trace.at(-1);
same([row.action,row.outcome,row.merge_sha],['land','merged',JSON.parse(fs.readFileSync(file('snapshot')))[7].merge_commit_sha]);
assert.equal(plane().length,2);
// T3 stops after a later step ended, before it saved that. The log has it.
const journal={land:script.journal.land};
const again=await resume({...run,journal});
assert.equal(again.outcome,'merged'); assert.equal(again.sends.length,0); assert.equal(plane().length,2);
assert.equal(again.trace.filter(r=>r.action==='serious-declined').length,1);
// One of the two was sent before T3 stopped.
reviewed(7,marked('declined',{},{serious:true}));
const seriousStop=await stopAt('tell-main-serious','land');
assert.equal(lastStep(),'stopped at tell-main-serious');
same((await resume(seriousStop)).sends.map(s=>s.thread),[mainThread]); t3Runs({});
// The run told Main everything, before this message went to the Coordinator.
const older=await stopAt('tell-coordinator','land');
appendRow({run:older.id,change_id:older.payload.change_id,action:'land',stage:'after-merge',outcome:'ok',step:'tell-main'});
const replayed=await resume(older);
assert.equal(replayed.outcome,'merged'); assert.equal(replayed.sends.length,0);
await endOfRun('land',older.payload,'cancelled',older.id); assert.equal(threadSends().length,0); t3Runs({});
// A mark between the merge and the message.
reviewed(7,marked('declined',{},{serious:true}));
const between=await stopAt('serious-declined','land');
t3Runs({[between.id]:crashed}); cli('settle','7',id,'fixed'); t3Runs({[between.id]:{status:'running'}});
assert.match((await resume(between)).sends[0].body,told);
// A batch: the PR of the combined commit is the one that merged.
reviewed(7); reviewed(8);
const batch=await stopAt('sent','land',[7,8]);
const both=await resume(batch);
assert.equal(both.outcome,'merged',JSON.stringify(both));
assert.equal(both.summary,JSON.parse(fs.readFileSync(file('snapshot')))[9].merge_commit_sha);
assert.match(both.sends[0].body,/pull\/7, Price .*pull\/8\./);
assert.equal(git('ls-remote','origin','refs/heads/land/*'),'');
// By the owner's override.
const target=repo+'#7@'+head;
decision('right',{key:'land-override:'+target,decision:'Override review for '+target+'?',choices:['override','hold']},'override','please override','incident');
fs.rmSync(recordDir(7),{recursive:true});
const forced=await resume(await stopAt('sent','land',[7],{override:'right'}));
assert.match(forced.sends[0].body,/without a review, by the owner's override\.$/); assert.equal(forced.trace.at(-1).action,'owner-override');
""")

    def test_an_unknown_merge_is_never_called_unmerged(self):
        self.journey(r"""
process.env.MERGE_GATE_READBACK_MS='1';
const unknown=result=>{
 assert.equal(result.outcome,'refused');
 assert.match(result.sends[0].body,/merge status unknown \(the merge was sent\) . check GitHub before retrying/);
 assert.doesNotMatch(result.sends[0].body,/no merge|not merged|did not/i);
};
// It merged, T3 was stopped, and GitHub does not answer afterwards.
reviewed(7);
const run=await stopAt('sent','land');
github(all=>all.fault='down');
const silent=await resume(run);
unknown(silent); assert.match(silent.summary,/^Interrupted\..*It is not known whether it merged\. Check GitHub/);
// gh fails. Only GitHub says whether it merged.
assert.equal((await land('merge-error')).outcome,'merged');
const failed=await land('merge-refused',[7],'',{change:r=>r});
unknown(failed); assert.match(failed.summary,/gh pr failed/);
""")

    def test_the_first_answer_is_kept_before_the_second_ask(self):
        self.journey(r"""
says=(name,brief,again)=>({rows:[],findings:[note(),...(again?[note({breaks:'It is slow.'})]:[])]});
const run=await stopAt('review-'+first.name+'-again','review');
const found=()=>readRecord(repo,7).findings.map(f=>f.breaks);
same(found(),['It loses a space.']);
await reject('',new RegExp('Run '+run.id+' has #7'),[7],'',{change:null});
assert.equal((await resume(run)).outcome,'incomplete');
same(found(),['It loses a space.','It is slow.']);
""")

    def test_a_finding_that_arrives_while_another_is_marked_stops_the_merge(self):
        self.journey(r"""
reviewed(7,withFinding());
const id='1-'+first.name+'-1';
const seat=readRecord(repo,7).rounds[0].reviewers.find(r=>r.name===first.name);
const late=n=>addEntry(repo,7,()=>({type:'answer',round:1,reviewer:seat,findings:[note({serious:true,breaks:'Lost value '+n+'.'})]}));
// The answer is saved after the mark was checked and before it is saved.
let checks=0;
addEntry(repo,7,r=>{ R.addMark(r,id,mark('declined')); if(!checks++) late(0); return {type:'mark',id,mark:mark('declined')}; });
assert.equal(checks,2,'the mark is checked again');
await reject('',new RegExp('#7: 1-'+first.name+'-2 is not marked\\. '),[7],'',{change:null});
// The real command, many at once, while answers keep coming.
for(let n=1;n<=8;n++) late(n);
const ids=readRecord(repo,7).findings.slice(1).map(f=>f.id);
const settles=ids.map(one=>new Promise((resolve,fail)=>require('node:child_process')
 .execFile(kit,['settle','7',one,'declined','It is meant to.'],{cwd:projectPath},error=>error?fail(error):resolve())));
// Each command that ends brings one more answer, while the others still run.
let more=8;
await Promise.all(settles.map(one=>one.then(()=>late(++more))));
const after=readRecord(repo,7);
assert.equal(after.findings.length,more+2);
same(Object.keys(after.marks).sort(),[id,...ids].sort());
await reject('',/is not marked/,[7],'',{change:null});
""")

    def test_a_serious_finding_stays_serious(self):
        self.journey(r"""
const risk=serious=>({findings:[note({serious,breaks:'Saving loses the last value.'})]});
const ids=['1-'+first.name+'-1','1-'+first.name+'-2'];
says=(name,brief,again)=>({rows:[],...(again?{}:risk(false))});
assert.equal((await review()).outcome,'incomplete');
cli('settle','7',ids[0],'follow-up','Fix it next week.');
says=()=>risk(true);
const whole=await review();
same(whole.record.findings.map(f=>[f.id,f.serious]),[[ids[0],false],[ids[1],true]]);
await reject('',new RegExp('#7: '+ids[1]+' is not marked\\. '),[7],'',{change:null});
assert.throws(()=>cli('settle','7',ids[1],'follow-up','Fix it next week.'),/serious\. .*--owner/);
// Marked fixed, and the recheck says it is not, without calling it serious again.
cli('settle','7',ids[1],'fixed');
assert(!whole.agents[0].brief.includes('the ID of a listed finding'));
says=(name,brief)=>{ assert(brief.includes('key (the ID of a listed finding that is not really fixed, otherwise the line it breaks, or "none")')); assert(brief.includes(ids[1]+': price.py:1 Saving loses the last value. (serious)')); return {findings:[note({key:ids[1],breaks:'It still does.'})]}; };
const recheck=await review();
same(recheck.record.findings.slice(2).map(f=>[f.breaks,f.serious]),[['It still does.',true]]);
await reject('',/2-.*-1 is not marked/,[7],'',{change:null});
""")

    def test_a_finding_that_never_happens_in_normal_use_is_dropped(self):
        self.journey(r"""
const id='1-'+first.name+'-1', made='The log is lost.';
fs.rmSync(file('decision'),{force:true});
says=()=>({findings:[note({breaks:made,happens:' ',serious:true}),note({serious:true})]});
const result=await review();
assert.equal(result.outcome,'reviewed'); assert.match(result.sends.at(-1).body,/: 1 findings to answer, 0 that stop nothing/);
same(result.record.findings.map(f=>[f.id,f.breaks]),[[id,note().breaks]]);
const stored=fs.readdirSync(recordDir(7)).map(name=>JSON.parse(fs.readFileSync(path.join(recordDir(7),name)))).find(entry=>entry.type==='answer');
same(stored.findings.map(f=>[f.breaks,f.happens]),[[made,' '],[note().breaks,note().happens]],'the raw answer is kept');
const row=result.trace.find(r=>r.outcome==='recorded');
same([row.findings,row.dropped],[2,1]);
const list=cli('settle','7');
assert(list.includes('occurs when: '+note().happens)); assert(!list.includes(made));
await reject('',new RegExp('complete\\. #7: '+id+' is not marked\\. '),[7],'',{change:null});
// The lead says it does not happen either, in one command.
assert.match(cli('settle','7',id,'declined','No name has two spaces.'),/is complete/);
const merged=await land('',[7],'',{change:null});
assert.equal(merged.outcome,'merged',JSON.stringify(merged));
assert(merged.sends[0].body.includes(note().breaks)); assert(!merged.sends[0].body.includes(made));
assert(!fs.existsSync(file('decision')),'no owner card');
same(log().filter(r=>r.action==='serious-declined').map(r=>r.text),[note().breaks]);
same(log().filter(r=>r.action==='change-settle'&&r.finding).map(r=>[r.finding,r.mark,r.trigger]),[[id,'declined',true]]);
// A reviewer that says it is not really fixed sees when it occurs, and is asked to say so again.
cli('settle','7',id,'fixed');
says=(name,brief)=>{ assert(brief.includes(id+': price.py:1 It loses a space. (serious) It occurs when: '+note().happens)); assert(brief.includes('fill in happens again'));
 return {findings:[note({key:id,breaks:'It still does.'})]}; };
data[7]=pin(commit('price-again',head,{'price.py':"print('a  b')\n"}));
same((await review()).record.findings.slice(1).map(f=>f.breaks),['It still does.']);
await reject('',/2-.*-1 is not marked/,[7],'',{change:null});
""")

    def test_an_answer_that_does_not_say_when_a_finding_occurs_is_turned_back(self):
        self.journey(r"""
const {happens,...without}=note({serious:true});
const {serious,...unsaid}=note();
says=()=>({findings:[unsaid]});
assert.equal((await review()).outcome,'incomplete','nor without saying whether it is serious');
const {already,...unchecked}=note();
says=()=>({findings:[unchecked]});
assert.equal((await review()).outcome,'incomplete','nor without saying whether it was so before');
says=()=>({findings:[without]});
const one=await review();
assert.equal(one.outcome,'incomplete'); assert.match(one.summary,new RegExp(first.name+' did not finish'));
same(one.record.rounds[0].reviewers.map(r=>r.name),[second.name]);
same(one.record.findings,[]);
await reject('',new RegExp(first.name+' has not finished'),[7],'',{change:null});
says=()=>({findings:[{...without,happens}]});
const two=await review();
assert.match(two.agents[0].brief,/Answer in this order/); assert.equal(two.outcome,'reviewed');
same(two.record.findings.map(f=>f.happens),[happens]);
""")

    def test_the_brief_says_which_lines_the_pr_claims(self):
        self.journey(r"""
const whole=await review();
assert.doesNotMatch(whole.agents[0].brief,/covers approved|a claim, not a fact|Report any change those lines/);
same(whole.trace.find(r=>r.outcome==='recorded').covers,[]);
data[7].body+='\r\nCovers: 2\r\n';
fs.rmSync(path.join(dir,'reviews'),{recursive:true});
says=()=>({findings:[note()]});
const part=await review();
const shows=brief=>{ for(const text of ['line-1: 1. Keep spaces','line-2: 2. Include','exclusion-1: No renames.','covers approved line-2.','a claim, not a fact','not a reason to set fits to false','Every exclusion applies in full'])assert(brief.includes(text),text); };
shows(part.agents[0].brief);
assert.match(part.agents[0].brief,/one for every key above, saying what you checked\. Skip none/);
same(part.trace.find(r=>r.outcome==='recorded').covers,[2]);
same(part.record.rounds[0].reviewers[0].covered,R.lineKeys(record,principlesText),'a row for every key is still needed');
cli('settle','7','1-'+first.name+'-1','fixed');
says=()=>({});
shows((await review()).agents[0].brief);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged');
""")

    def test_a_reviewer_is_shown_what_the_owner_will_be_able_to_do(self):
        self.journey(r"""
assert.doesNotMatch((await review()).agents[0].brief,/no test proving it/);
const wished={...record,examples:['You type a price and its spaces stay.'],card:'wished'};
wished.sha256=hashIntent(wished); decision('wished',question(wished),'approve','approve');
fs.writeFileSync(path.join(dir,'intents',wished.sha256+'.json'),JSON.stringify(wished));
data[7].body=data[7].body.replace(record.sha256,wished.sha256);
assert.match((await review()).agents[0].brief,/Report a sentence this PR should deliver that has no test proving it:\nYou type a price and its spaces stay\./);
""")

    def test_review_does_not_start_cases(self):
        self.journey(r"""
data[7]=pin(commit('told',base,{'README.md':'Wait.'}));
const result=await review(7);
assert.equal(result.outcome,'reviewed');
assert(!result.trace.some(r=>r.stage==='agent-cases'));
assert(!fs.existsSync(file('cases')));
""")

    def test_a_reviewer_that_skips_a_line_has_not_finished(self):
        self.journey(r"""
const without=(...skip)=>({rows:R.lineKeys(record,principlesText).filter(key=>!skip.includes(key)).map(key=>({key,checked:'read it'}))});
// The second answer counts as much as the first. What a row says is never judged.
says=(name,brief,again)=>again?{rows:[{key:'line-1',checked:' '}],findings:[note({breaks:'It is slow.'})],fits:false,fitsReason:'It drops line 2.'}
 :{...without('line-1','line-2'),findings:[note()]};
const result=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.deepEqual(result.agents.map(c=>c.name).sort(),['review-'+first.name,'review-'+first.name+'-again','review-'+second.name].sort());
assert(result.agents.find(c=>c.name.endsWith('-again')).brief.endsWith('line-1, line-2\nJob: AGENT-467\nSeat: as '+result.agents.find(c=>c.name.endsWith('-again')).thread.threadId));
assert.equal(result.outcome,'incomplete');
assert.match(result.sends.at(-1).body,new RegExp('Not finished: '+first.name+'\\. '+first.name+' skipped line-2\\. Run change review 7 again'));
assert(result.trace.some(r=>r.outcome==='incomplete'&&r.reviewer===first.name&&r.skipped.join()==='line-2'));
const ids=['1-'+first.name+'-1','1-'+first.name+'-2'];
same(result.record.findings.map(f=>[f.id,f.breaks]),[[ids[0],'It loses a space.'],[ids[1],'It is slow.'],[doubt(first),'It drops line 2.']]);
for(const id of ids) cli('settle','7',id,'declined','It is meant to.');
cli('settle','7',doubt(first),'wrong','It is meant to.','price.py:1');
await reject('',new RegExp('complete\\. #7: '+first.name+' has not finished and skipped line-2\\.'),[7],'',{change:null});
// The same reviewer reads it all again. What it said before stands.
says=()=>({findings:[note()]});
const whole=await review();
assert.match(whole.agents[0].brief,/Answer in this order/);
assert.equal(whole.outcome,'reviewed');
assert.equal(whole.record.rounds.length,1);
same(whole.record.findings.map(f=>f.id),[...ids,doubt(first)]);
assert.equal((await land('',[7],'',{change:null})).outcome,'merged','the marks still count');
""")
        self.journey(r"""
says=(name,brief,again)=>again?{fits:false,fitsReason:'It drops line 2.'}:{rows:[]};
flush();
const {result}=await going('review',{project:'p',projectPath,repo,pr:7,change_id:'personal'},'personal');
assert.equal(result.outcome,'reviewed',JSON.stringify(result));
same(readRecord(repo,7).findings.map(f=>[f.key,f.breaks]),[['fits','It does not fit the approved request: It drops line 2.']]);
""", repo='cartwmic/scratch')

    def test_hints_that_fail_change_nothing(self):
        self.journey(r"""
fs.writeFileSync(path.join(bin,'agent-check'),'#!/bin/sh\ncat >/dev/null\necho reassess\n',{mode:0o755});
const hinted=await review();
assert.match(hinted.agents[0].brief,/Hints from a small model\. They may be wrong\.\n.*price\.py.*\n.*bigger than the request/);
assert.equal(hinted.record.findings.length,0,'a hint is not a finding');
// A piece too big for the small model is logged, and the reviewers still get it.
const small=data[7];
fs.rmSync(path.join(dir,'reviews'),{recursive:true});
data[7]=pin(commit('large',base,{'price.py':'a'.repeat(300000),'other':'ok'}));
const large=await review();
assert.equal(large.outcome,'reviewed');
assert(large.trace.some(r=>r.stage==='hint'&&r.outcome==='abstain'&&r.reason==='oversized'&&r.hunks.length===1),JSON.stringify(large.trace));
data[7]=small;
fs.rmSync(path.join(dir,'reviews'),{recursive:true});
fs.rmSync(path.join(bin,'agent-check')); server.close(); server.closeAllConnections();
const plain=await review();
assert.equal(plain.outcome,'reviewed',JSON.stringify(plain));
assert.doesNotMatch(plain.agents[0].brief,/Hints/);
assert(plain.trace.some(r=>r.stage==='hint'&&r.outcome==='refused'));
""")

    def test_a_review_counts_only_when_t3_shows_the_right_model_ran(self):
        self.journey(r"""
let fault='';
says=()=>({fault});
const refusedFor=async(kind,match)=>{
 fault=kind;
 const got=await review();
 assert.equal(got.outcome,'incomplete',kind); assert(!got.record.rounds[0].reviewers.some(r=>r.name===first.name),kind);
 assert(got.trace.some(r=>r.outcome==='refused'&&match.test(r.reason)),JSON.stringify(got.trace));
};
script.fails=()=>'it timed out';
await refusedFor('',new RegExp('^'+first.name+' did not finish$'));
script.fails=()=>'';
await refusedFor('missing-model',new RegExp('Missing executedModel for '+first.name));
// Only Gemini model names carry the effort.
await refusedFor('effort',new RegExp('Another model ran for '+first.name));
// The run names no model, but its provider turn does.
fault='projected';
const shown=await review();
assert.equal(shown.outcome,'reviewed'); assert.equal(shown.record.rounds[0].reviewers.find(r=>r.name===first.name).executedModel,first.model);
process.env.SEAT_MODELS_PATH=seatFile(m=>m.reviewers=[first,second]);
assert.match(second.model,/^gemini-/);
fs.rmSync(recordDir(7),{recursive:true,force:true});
says=name=>({fault:name===second.name?'effort':''});
const suffixed=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.equal(suffixed.outcome,'reviewed');
assert.equal(suffixed.record.rounds[0].reviewers[1].executedModel,second.model+'-xhigh');
assert.match(suffixed.sends[0].body,/0 findings to answer, 0 that stop nothing/); assert.doesNotMatch(suffixed.sends[0].body,/change settle/);
""")

    def test_a_cancelled_or_refused_review_says_so(self):
        self.journey(r"""
const payload={project:'p',projectPath,repo,pr:7,change_id:'stop-1',notifyThreadId:'lead-thread'};
flush(); fs.rmSync(t3SendLog,{force:true});
script.suspendAt=name=>name==='review-'+first.name;
const stopped=await runUntilSuspended('review',payload);
assert.equal(stopped.suspended,true); assert.equal(threadSends().length,0);
await endOfRun('review',payload,'cancelled',stopped.runId);
assert.equal(threadSends().length,1); assert.match(threadSends()[0].body,/ended: cancelled/);
// The log has one last row for the run, also when T3 calls again.
await endOfRun('review',payload,'cancelled',stopped.runId);
const last=change_id=>log().filter(r=>r.change_id===change_id&&r.stage==='result');
same(last('stop-1').map(r=>[r.action,r.outcome,r.run,r.reason,r.pr]),[['review','cancelled',stopped.runId,'cancelled by the owner',7]]);
assert(last('stop-1')[0].duration_ms>0);
await endOfRun('review',{...payload,change_id:'stop-2'},'failed','run-2');
same(last('stop-2').map(r=>[r.outcome,r.reason]),[['failed','the review did not end']]);
// A log it cannot read does not stop the notice.
const state=process.env.XDG_STATE_HOME;
process.env.XDG_STATE_HOME=path.join(tmpRoot,'bad-state');
fs.mkdirSync(path.join(process.env.XDG_STATE_HOME,'coordinator/actions.jsonl'),{recursive:true});
await endOfRun('review',{...payload,change_id:'stop-3'},'failed','run-3');
assert.match(fs.readFileSync(path.join(process.env.XDG_STATE_HOME,'agent-ops/workflows.jsonl'),'utf8'),/"stage":"result","outcome":"failed".*action_log_error/);
process.env.XDG_STATE_HOME=state;
script.suspendAt=null;
const body=data[7].body;
data[7].body='';
const refused=await review(7,{T3CODE_THREAD_ID:'lead-thread'});
assert.equal(refused.outcome,'refused'); assert.match(refused.sends[0].body,/include one Intent line/);
const [{change_id,run}]=refused.trace;
await endOfRun('review',{...payload,change_id},'cancelled',run);
assert.equal(last(change_id).filter(r=>r.action==='review').length,1,'a run that logged its result gets no second one');
// main already has everything the PR has.
data[7].body=body; data.base=head;
const nothing=await review();
assert.equal(nothing.outcome,'refused'); assert.match(nothing.summary,/Nothing to review/); assert.equal(nothing.agents.length,0);
""")


class CausedBy(unittest.TestCase):
    """The rule in workflow_clients/land-io.ts: which merges are repairs, and what each one says."""

    def test_what_a_repair_says(self):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert=require('node:assert'); // not strict: the object comes from another realm
const {causedBy}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
const read=(line,title='Price',branch='price')=>causedBy({title,branch,body:'What\r\n'+(line??'')+'\r\nPlane: X-1'},'o/app');
const fault=(cause,text,named)=>({outcome:'fault',cause,text,...(named!==undefined&&{named})});
for(const [line,want] of [
 ['#5, it broke. A reviewer had named it: yes',fault('o/app#5','it broke. A reviewer had named it: yes',true)],
 ['#5 it broke. a reviewer had named it: No.',fault('o/app#5','it broke. a reviewer had named it: No.',false)],
 ['some-owner/other.repo#12, it broke',fault('some-owner/other.repo#12','it broke')],
 ['#5, <what went wrong>. Serious: yes|no. A reviewer had named it: yes|no',fault('o/app#5','<what went wrong>. Serious: yes|no. A reviewer had named it: yes|no')],
 ...['Not a recent change.','not a recent change. A reviewer had named it: yes'].map(line=>[line,{outcome:'not-recent'}]),
 ...['','somebody','#5','12, it broke','#0, it broke','#<number>, <what went wrong>. Serious: yes|no. A reviewer had named it: yes|no','../..#5, it broke','a/b/c#5, it broke'].map(line=>[line,{outcome:'missing'}]),
]) assert.deepEqual(read('Caused by: '+line),want,line);
assert.equal(read('Caused by: #5, it broke. Serious: yes. A reviewer had named it: no').serious,true);
assert.equal(read('Caused by: #5, it broke. Serious: no. A reviewer had named it: yes').serious,false);
assert.deepEqual(read('caused by:#5, it broke'),fault('o/app#5','it broke'));
for(const at of ['fix: the price','Fix the price','fix(price): it','Repair it','Revert "Price"','fix/price','revert-5-price']) for(const args of [[at,'x'],['x',at]]) assert.deepEqual(read(null,...args),{outcome:'missing'},at);
for(const at of ['Price','Fixture','fixtures/x','Prefix it','land: fix it','Reverting it']) assert.equal(read(null,at,at),null,at);
console.log(JSON.stringify({ok:true}));""")["ok"])


class ReviewRecord(unittest.TestCase):
    """The rules in change/review.ts and the files that keep its records. No workflow, repository or model."""

    def check(self, code):
        self.assertTrue(run_harness(self._testMethodName, r"""
const assert=require('node:assert/strict');
const R=globals.__loadHarnessFile('change/review.ts');
const intent={repo:'cartwmic/scratch',source:'owner',lines:['1. One.','2. Two.'],exclusions:['None.'],
 plane:'Plane: AGENT-467',design:'design: reviewed design-1',exceptions:[]};
const [a,b]=[{name:'astra',model:'m1'},{name:'nova',model:'m2'}];
const empty={repo:intent.repo,pr:7,rounds:[],findings:[],marks:{}};
const at=(head,text='text')=>({head:head.repeat(40),fork:'f'.repeat(40),intent:text,run:'run-'+head});
const done=(seat,extra={})=>({...seat,executedModel:seat.model,kind:'full',covered:[],skipped:[],fits:true,fitsReason:'yes',...extra});
const found={key:'principle-1',where:'price.py:1',breaks:'It loses a space.',serious:false};
const risk={...found,serious:true};
const mark=(kind,reason='because',card='')=>({mark:kind,...(kind==='declined'?{proof:'price.py:1'}:{}),reason,at:'2026-12-22T00:00:00Z',card});
const open=(record,head='a',text='text',seats=[a,b])=>R.openReasons(record,head.repeat(40),text,seats);
""" + code + "\nconsole.log(JSON.stringify({ok:true}));")["ok"])

    def test_cut_history_grouping_and_possible_waits(self):
        self.check(r"""
const first={id:'1',text:'Review cut one'}, second={id:'2',text:'Review cut two\nSame delay as comment: 1'};
const correction={id:'3',text:'Review cut one\nReplaces comment: 1'};
same(R.activeComments([first,second]).map(R.delayGroup),['1','1']);
same(R.activeComments([first,second,correction]).map(R.delayGroup),['1','3']);
assert(R.checkDelay(false,false,[],[],[]));
for(const reason of [[true,false,[],[],[]],[false,true,[],[],[]],[false,false,['open'],[],[]],
                     [false,false,[],['waiting'],[]],[false,false,[],[],['lost']]])
  assert(!R.checkDelay(...reason));
const doubt=why=>done(a,{fits:false,fitsReason:why});
const once=R.addReview(R.newRound(empty,at('a')),1,doubt('Missing detail'),[]);
const id='1-astra-fits', cut={impact:'proof',loss:'Detail',recommendation:'Wait',list:'TASK-8',comment:'7'};
const asked=R.addMark(once,id,{...mark('follow-up','why','old'),cut});
for(const changed of [R.addReview(asked,1,doubt('Another gap'),[]),R.addMark(asked,id,mark('fixed'))]){
  assert(!changed.marks[id]?.cut);
  same(changed.lastCuts[id],asked.marks[id]);
}
""")

    def test_a_record_is_complete_only_when_every_reviewer_finished_and_every_serious_finding_is_marked(self):
        self.check(r"""
same(open(null),['there is no review']);
let record=R.newRound(empty,at('a'));
same(open(record),['astra has not finished','nova has not finished']);
record=R.addReview(record,1,done(a),[risk,risk]);
same(record.findings.map(f=>f.id),['1-astra-1','1-astra-2']);
same(R.addReview(record,1,done(a),[risk]),record,'a repeated answer adds nothing');
same(open(record),['nova has not finished','1-astra-1 is not marked','1-astra-2 is not marked']);
record=R.addReview(record,1,done(b),[]);
record=R.addMark(record,'1-astra-1',mark('declined'));
record=R.addMark(record,'1-astra-2',mark('follow-up','because','card'));
same(open(record),[]);
same(open(R.newRound(record,at('b')),'b'),['astra has not finished','nova has not finished'],'a new head starts again');
assert.match(open(record,'b')[0],/last review is for a{9}, not b{9}/);
assert.match(open(record,'a','other')[0],/earlier approved text/);
same(open(record,'a','text',[a,{...b,model:'m3'}]),['nova has not finished'],'another model has not reviewed');
record.marks['1-astra-1'].reason=' ';
same(open(record),['1-astra-1 is declined without a reason']);
for(const [id,bad] of [['9-astra-1',mark('declined')],['1-astra-1',mark('ignored')],['1-astra-1',mark('declined',' ')],['1-astra-1',mark('follow-up','')]])
 assert.throws(()=>R.addMark(record,id,bad));
""")

    def test_a_failed_repair_brings_back_the_checks_of_the_earlier_reports(self):
        self.check(r"""
const earlier=R.addReview(R.newRound(empty,at('a')),1,done(a),[found,risk]);
const waiting=R.addReview(earlier,1,done(b,{skipped:['line-2'],checks:[{key:'principle-1',checked:'Read the caller.'}]}),[risk]);
const first=R.addReview(waiting,1,done(b,{checks:[{key:'line-2',checked:'Read another caller.'}]}),[]);
const fixed=R.addMark(first,'1-nova-1',mark('fixed'));
const second=R.addReview(R.newRound(fixed,at('b')),2,done(a),[{...risk,key:'1-nova-1'}]);
const third=R.addReview(R.newRound(R.addMark(second,'2-astra-1',mark('fixed')),at('c')),3,done(b),
 [{...risk,key:'2-astra-1'}, {...risk,key:'1-nova-1',breaks:'Also on exit.'}]);
same(R.repairList(third).findings.map(({item,active,checks})=>[item.id,active,checks]),[
 ['1-astra-2',true,[{reviewer:'nova',key:'principle-1',checked:'Read the caller.'}]],['3-nova-1',true,[]],['2-astra-1',true,[]],
 ['1-nova-1',true,[]],['3-nova-2',true,[]],['1-astra-1',false,[]]]);
same(R.repairList(earlier).findings.map(row=>row.checks),[[],[]]);
const recheck=R.addReview(R.newRound(fixed,at('b')),2,done(a,{checks:[
 {key:'1-nova-1',checked:'Read the other caller.'},{key:'1-astra-1',checked:'Read the first path.'},
 {key:'line-2',checked:'Another promise.'}
]}),[{...risk,breaks:'Retry loses spaces.'},{...risk,breaks:'Cancel loses spaces.'}]);
same(R.repairList(recheck).repairs.flatMap(row=>row.checks).map(({key,checked})=>({key,checked})),[
 {key:'1-nova-1',checked:'Read the other caller.'},{key:'1-astra-1',checked:'Read the first path.'}]);
const changed=R.addReview(R.newRound(fixed,at('b','different')),2,recheck.rounds[1].reviewers[0],[risk]);
same(R.repairList(changed).findings.flatMap(row=>row.checks),
 [{reviewer:'nova',key:'principle-1',checked:'Read the caller.'}]);
""")

    def test_fit_and_other_promises_keep_the_original_repair_evidence(self):
        self.check(r"""
const fit={fits:false,fitsReason:'It moves the job.'};
const original=R.addReview(R.newRound(empty,at('a')),1,done(a,fit),[risk]);
const fixed=R.addMark(R.addMark(original,'1-astra-fits',mark('fixed')),'1-astra-1',mark('fixed'));
const declined=R.addMark(original,'1-astra-fits',mark('declined'));
const repeated=R.addReview(R.newRound(declined,at('b')),2,done(a,fit),[]);
assert(R.repairList(repeated).findings.some(r=>r.active && r.item.id==='1-astra-fits'));
const checks=[{key:'1-astra-fits',checked:'Followed the job.'},{key:'1-astra-1',checked:'Read the save path.'}];
const retry=R.addReview(R.newRound(fixed,at('b')),2,done(a,{...fit,checks,covered:checks.map(c=>c.key)}),[]);
const both=R.addReview(retry,2,done(b,{checks:[checks[1]]}),[{...risk,key:'line-2'}]);
const rows=R.repairList(both).findings.filter(r=>r.active);
same(rows.map(r=>r.item.id),['2-astra-fits','1-astra-fits','2-nova-1']);
same(R.repairList(both).repairs.flatMap(r=>r.checks).map(x=>[x.reviewer,x.key,x.checked]),[
 ['astra','1-astra-fits','Followed the job.'],['astra','1-astra-1','Read the save path.'],['nova','1-astra-1','Read the save path.']]);
const personal=R.addReview(R.newRound(fixed,at('c','changed')),2,done(b,fit),[
 {...risk,key:'fits',breaks:'1-astra-1: Still missing the text.'}]);
same(R.repairList(personal).findings.filter(r=>r.active).map(r=>r.item.id),['2-nova-1','1-astra-1']);
""")

    def test_report_edits_need_a_read_even_on_the_same_commit(self):
        self.check(r"""
const first={...at('a'),report:'original'};
const read=R.addReview(R.newRound(empty,first),1,done(a),[]);
same(R.newRound(read,first).rounds.length,1);
const changed=R.newRound(read,{...first,report:'edited'});
same(changed.rounds.length,2);
assert.equal(R.assignment(changed,a).since,undefined);
same(R.assignment(R.newRound(read,{...at('b'),report:'original'}),a).since.head,first.head);
""")

    def test_the_mark_dates_the_fix_and_the_finding_identifies_its_reviewer(self):
        self.check(r"""
const original=R.addReview(R.newRound(empty,at('a')),1,done(a,{thread:'origin'}),[risk]);
const late=(record,target=at('b'))=>R.firstLook(R.addMark(record,'1-astra-1',mark('fixed')),target,[a,b]);
const interrupted=R.newRound(original,at('b'));
same(late(interrupted),[a]);
same(late(R.addReview(interrupted,2,done(b),[]),at('c')),[a]);
same(late(R.addReview(interrupted,2,done(b),[risk])),[]);
const intervening=R.addReview(interrupted,2,done(a,{thread:'later'}),[]);
const next=R.newRound(R.addMark(intervening,'1-astra-1',mark('fixed')),{...at('c'),look:'first',required:[a]});
const job=R.assignment(next,a);
same([job.raiser?.thread,job.before.thread,job.since.head],['origin','later',at('b').head]);
const merged={...at('b'),fork:'new'};
same(late(R.newRound(original,merged),merged),[]);
same(late(R.newRound(original,at('b','new')),at('b','new')),[]);
same(R.firstLook(R.newRound(R.addMark(original,'1-astra-1',mark('fixed')),at('b')),at('b'),[a,b]),[]);
""")

    def test_available_finder_checks_first_even_when_the_other_is_replaced(self):
        self.check(r"""
let r=R.newRound(empty,at('a'));
r=R.addReview(r,1,done(a),[risk]);
r=R.addReview(r,1,done(b),[risk]);
for(const id of ['1-astra-1','1-nova-1']) r=R.addMark(r,id,mark('fixed'));
const replacement={name:'third',model:'m3'};
same(R.firstLook(r,at('b'),[a,replacement]),[a]);
same(R.assignment(R.newRound(r,at('b')),replacement).fixed.map(f=>f.id),['1-astra-1','1-nova-1']);
""")

    def test_first_look_rechecks_serious_fit_and_respects_answers(self):
        self.check(r"""
let r=R.newRound(empty,at('a'));
r=R.addReview(r,1,done(a,{thread:'original',fits:false}),[]);
r=R.addMark(r,'1-astra-fits',mark('fixed'));
const pick=(record,target=at('b'))=>R.firstLook(record,target,[a,b]);
same(pick(r),[a]);
same(pick(r,at('b','new')),[]);
same(R.firstLook(r,at('b'),[{...a,model:'other'},b]),[]);
same(pick(r,{...at('b'),fork:'new'}),[]);
const merged={...at('m'),fork:'new'};
const carried=R.addReview(R.newRound(r,merged),2,done(a,{kind:'unchanged'}),[]);
same(pick(carried,{...at('b'),fork:'new'}),[]);
same(R.assignment(r,a).before.thread,'original');
assert.equal(R.assignment(r,{...a,model:'other'}).before,undefined);
const first=R.newRound(r,{...at('b'),look:'first',required:[a]});
assert(!R.firstLookPassed(first,2));
const rejected=R.addReview(first,2,done(a,{thread:'again'}),[risk]);
same(R.assignment(rejected,a).before.thread,'again');
assert(!R.firstLookPassed(rejected,2));
same(R.circles(rejected,[a,b]).kind,'check-model');
for(const answer of [mark('declined'),mark('follow-up','later','card')]){
 const settled=R.addMark(rejected,'2-astra-1',answer);
 assert(R.firstLookPassed(settled,2));
 same(pick(settled),[]);
 assert(open(settled,'b').length);
}
same(pick(R.addMark(rejected,'2-astra-1',mark('fixed'))),[a]);
const clean=R.addReview(first,2,done(a),[]);
assert(R.firstLookPassed(clean,2));
const whole=R.newRound(clean,at('b'));
same(pick(whole),[]);
same(R.newRound(whole,at('b')),whole);
same(R.assignment(whole,a).fixed.map(f=>f.id),['1-astra-fits']);
const linked=R.addReview(whole,3,done(b),[{...risk,key:'1-astra-fits'}]);
same(R.circles(linked,[a,b]).kind,'churn');
""")

    def test_circles_checks_links_first_resets_on_clean_round_and_hands_unlinked_episodes_to_model(self):
        self.check(r"""
const mk = (rounds) => {
  let rec = empty;
  rounds.forEach((items, i) => {
    const h = String.fromCharCode(97 + (i % 26));
    rec = R.newRound(rec, at(h, items.intent ?? 'text'));
    if (items.unchanged) {
      rec = R.addReview(rec, i + 1, done(a, {kind: 'unchanged'}), []);
    } else {
      rec = R.addReview(rec, i + 1, done(a, {kind: i === 0 ? 'full' : 'fixes', fits: items.fits ?? true, fitsReason: items.fitsReason ?? (items.fits === false ? 'mismatch' : 'yes')}), items.findings ?? []);
    }
    for (const [id, m] of Object.entries(items.marks ?? {})) {
      rec = R.addMark(rec, id, mark(m));
    }
  });
  return rec;
};
same(R.circles(mk([{findings: [risk]}])), null);
same(R.circles(mk([{findings: [risk]}, {findings: [{...found, breaks: 'Small nit.'}, {...risk, already: true}]}])), {kind: 'progress', reason: 'no stopping findings'});
same(R.circles(mk([{findings: [risk]}, {findings: []}, {findings: [risk]}])), {kind: 'progress', reason: 'first failing round after a clean round'});
const linked = R.circles(mk([
  {findings: [risk], marks: {'1-astra-1': 'fixed'}},
  {findings: [{...risk, key: '1-astra-1', breaks: 'Still broken.'}]},
]));
same(linked, {kind: 'churn', source: 'links', reason: 'reviewer linked unfixed 1-astra-1', links: ['1-astra-1']});
const declinedNotLinked = R.circles(mk([
  {findings: [risk], marks: {'1-astra-1': 'declined'}},
  {findings: [{...risk, key: '1-astra-1', breaks: 'Still broken.'}]},
]));
same(declinedNotLinked?.kind, 'check-model');
const unlinkedAcrossRewrite = R.circles(mk([
  {findings: [risk], intent: 'v1'},
  {unchanged: true, intent: 'v1'},
  {findings: [{...risk, breaks: 'Different wording.'}], intent: 'v2'},
]));
same(unlinkedAcrossRewrite, {
  kind: 'check-model',
  rounds: [
    [{where: 'price.py:1', breaks: 'It loses a space.'}],
    [{where: 'price.py:1', breaks: 'Different wording.'}],
  ],
});
// Fit-doubt reference ("1-astra-1: ...") and personal non-serious fit doubt both trigger links without calling model.
const fitLink = R.circles(mk([
  {findings: [risk], marks: {'1-astra-1': 'fixed'}},
  {findings: [], fits: false, fitsReason: '1-astra-1: still does not fit'},
]));
same(fitLink, {kind: 'churn', source: 'links', reason: 'reviewer linked unfixed 1-astra-1', links: ['1-astra-1']});
const personalFitLink = R.circles(mk([
  {findings: [risk], marks: {'1-astra-1': 'fixed'}},
  {findings: [{key: 'fits', where: '', breaks: 'It does not fit: 1-astra-1: still broken', serious: false}]},
]));
same(personalFitLink, {kind: 'churn', source: 'links', reason: 'reviewer linked unfixed 1-astra-1', links: ['1-astra-1']});
// Finding from before a clean round reset does not trigger a link alert in the new episode.
const preReset = R.circles(mk([
  {findings: [risk]},
  {findings: []},
  {findings: [{...risk, breaks: 'Fresh bug.'}], marks: {'1-astra-1': 'fixed'}},
  {findings: [{...risk, key: '1-astra-1', breaks: 'Old ref.'}]},
]));
same(preReset?.kind, 'check-model');
// Small (non-serious) and pre-existing parents marked fixed in the current episode still trigger links (both direct key and fit-reason ref).
const smallParentDirect = R.circles(mk([
  {findings: [risk, found], marks: {'1-astra-2': 'fixed'}},
  {findings: [{...risk, key: '1-astra-2', breaks: 'Small finding still broken.'}]},
]));
same(smallParentDirect, {kind: 'churn', source: 'links', reason: 'reviewer linked unfixed 1-astra-2', links: ['1-astra-2']});
const smallParentFit = R.circles(mk([
  {findings: [risk, {...risk, already: true}], marks: {'1-astra-2': 'fixed'}},
  {findings: [], fits: false, fitsReason: '1-astra-2: still broken'},
]));
same(smallParentFit, {kind: 'churn', source: 'links', reason: 'reviewer linked unfixed 1-astra-2', links: ['1-astra-2']});
// Empty latest round (no reviewer saved an answer) returns null instead of re-judging the previous round.
let withEmptyLatest = mk([{findings: [risk]}, {findings: [{...risk, breaks: 'Still broken.'}]}]);
withEmptyLatest = R.newRound(withEmptyLatest, at('c'));
same(R.circles(withEmptyLatest, [a]), null, 'empty latest round must not re-judge round 2');
// Changing a reviewer or model after a complete clean round does not undo that clean round (both with required seats recorded and on legacy records).
const b2 = {name: 'nova', model: 'm2'};
const c = {name: 'echo', model: 'm3'};
let changedSeats = R.newRound(empty, {...at('a'), required: [a, b]});
changedSeats = R.addReview(changedSeats, 1, done(a), [risk]);
changedSeats = R.addReview(changedSeats, 1, done(b), []);
changedSeats = R.newRound(changedSeats, {...at('b'), required: [a, b]});
changedSeats = R.addReview(changedSeats, 2, done(a, {kind: 'fixes'}), []);
changedSeats = R.addReview(changedSeats, 2, done(b, {kind: 'fixes'}), []);
changedSeats = R.newRound(changedSeats, {...at('c'), required: [a, c]});
changedSeats = R.addReview(changedSeats, 3, done(a, {kind: 'fixes'}), []);
changedSeats = R.addReview(changedSeats, 3, done(c, {kind: 'full'}), [risk]);
same(R.circles(changedSeats, [a, c]), {kind: 'progress', reason: 'first failing round after a clean round'}, 'replacing reviewer does not undo clean round 2');
let upgradedModel = R.newRound(empty, at('a'));
upgradedModel = R.addReview(upgradedModel, 1, done(a), [risk]);
upgradedModel = R.addReview(upgradedModel, 1, done(b), []);
upgradedModel = R.newRound(upgradedModel, at('b'));
upgradedModel = R.addReview(upgradedModel, 2, done(a, {kind: 'fixes'}), []);
upgradedModel = R.addReview(upgradedModel, 2, done(b, {kind: 'fixes'}), []);
upgradedModel = R.newRound(upgradedModel, at('c'));
upgradedModel = R.addReview(upgradedModel, 3, done(a, {kind: 'fixes'}), []);
upgradedModel = R.addReview(upgradedModel, 3, done(b2, {kind: 'full'}), [risk]);
same(R.circles(upgradedModel, [a, b2]), {kind: 'progress', reason: 'first failing round after a clean round'}, 'upgrading reviewer model on legacy record does not undo clean round 2');
// Incomplete round (reviewer b never finished) does not reset the cycle, and a link from reviewer a alerts even while b is missing.
let twoSeat = R.newRound(empty, {...at('a'), required: [a, b]});
twoSeat = R.addReview(twoSeat, 1, done(a), []);
twoSeat = R.addReview(twoSeat, 1, done(b), [risk]);
twoSeat = R.addMark(twoSeat, '1-nova-1', mark('fixed'));
twoSeat = R.newRound(twoSeat, {...at('b'), required: [a, b]});
twoSeat = R.addReview(twoSeat, 2, done(a, {kind: 'fixes'}), []);
same(R.circles(twoSeat, [a]), null, 'removing the missing reviewer cannot complete a round');
same(R.circles(twoSeat, [a, b]), null, 'incomplete round with no link returns null instead of resetting');
twoSeat = R.newRound(twoSeat, {...at('c'), required: [a, b]});
twoSeat = R.addReview(twoSeat, 3, done(b, {kind: 'fixes'}), [{...risk, key: '1-nova-1', breaks: 'Still broken.'}]);
same(R.circles(twoSeat, [a, b]), {kind: 'churn', source: 'links', reason: 'reviewer linked unfixed 1-nova-1', links: ['1-nova-1']}, 'incomplete round 2 did not reset cycle and linked finding alerts even before reviewer a finishes');
""")

    def test_summarize_circles_alerts_counts_per_source_and_keeps_latest_reasons(self):
        self.check(r"""
const alert = (pr, round, source) => ({action: 'review', stage: 'circles', outcome: 'churn', source, repo: 'o/r', pr, round});
const grade = (pr, round, outcome, source) => ({action: 'circles-grade', stage: 'result', outcome, source, repo: 'o/r', pr, round});
const rows = [
  alert(1, 2, 'links'), grade(1, 2, 'right', 'links'),
  alert(2, 2, 'links'), grade(2, 2, 'wrong', 'links'),
  alert(3, 2, 'model'), grade(3, 2, 'right', 'model'),
  alert(4, 2, 'model'), grade(4, 2, 'wrong', 'model'),
  alert(5, 3, 'links'),
];
const s1 = R.summarizeCirclesAlerts(rows);
same(s1.total, 5);
same([s1.graded, s1.right, s1.wrong, s1.ungraded], [4, 2, 2, 1]);
same(s1.bySource.links, {total: 3, right: 1, wrong: 1, ungraded: 1});
same(s1.bySource.model, {total: 2, right: 1, wrong: 1, ungraded: 0});
rows.push({...grade(5, 3, 'wrong', 'links'), reason:'Different causes'});
const three = R.summarizeCirclesAlerts(rows);
same([three.wrong, three.ungraded], [3, 0]);
same('courseChange' in three, false);
rows.push({...grade(5, 3, 'right', 'links'), reason:'Same fault on replay'});
const revised = R.summarizeCirclesAlerts(rows);
same([revised.wrong, revised.right], [2, 3]);
same(revised.reasons, {'o/r#5@3':{grade:'right',reason:'Same fault on replay'}});
""")

    def test_minor_approved_findings_need_checked_answers(self):
        self.check(r"""
for(const key of ['line-1','exclusion-1','fits']){
 const rec=R.addReview(R.newRound(empty,at('a')),1,done(a),[{...found,key,already:true}]);
 const id='1-astra-1', left=r=>open(r,'a','text',[a]);
 same(left(rec),[id+' is not marked']);
 assert.throws(()=>R.addMark(rec,id,{...mark('declined'),proof:''}),/evidence/);
 assert.throws(()=>R.addMark(rec,id,mark('follow-up')),/cut/);
 const declined=R.addMark(rec,id,mark('declined'));
 if(key==='fits') assert.match(left(declined)[0],/Ask astra once/);
 else same(left(declined),[]);
 same(left(R.addMark(rec,id,{...mark('declined'),confirmation:{reviewer:a.name,model:a.model,agreed:true,reason:'Checked'}})),[]);
 const fixed=R.addMark(rec,id,mark('fixed','Restored spacing'));
 same(left(fixed),[id+' is marked fixed but not rechecked']);
 const repeat=R.addReview(R.newRound(fixed,at('b')),2,done(a),[{...found,key:id}]);
 same(open(repeat,'b','text',[a]),['2-astra-1 is not marked']);
 const cut={impact:'small',loss:'later',recommendation:'accept',list:'TASK-1',comment:'saved'};
 same(left(R.addMark(rec,id,{...mark('follow-up'),cut})),[]);
 assert.match(left(R.addMark(rec,id,{...mark('follow-up'),cut:{...cut,comment:'pending'}}))[0],/confirm the shared entry/);
 for(const impact of ['cost','proof','safety','noticeable'])
   assert.throws(()=>R.addMark(rec,id,{...mark('follow-up'),cut:{...cut,impact}}),/approval/);
}
""")

    def test_a_small_finding_stops_nothing_and_an_unknown_one_is_serious(self):
        self.check(r"""
const with_=(...items)=>R.replay(intent.repo,7,[{type:'round',...at('a')},{type:'answer',round:1,reviewer:done(a),findings:items}]);
const left=record=>open(record,'a','text',[a]);
same(left(with_(found)),[]);
same(left(R.addMark(with_(found),'1-astra-1',mark('fixed',''))),[],'a small fix is not rechecked');
// Without a plain `false` nobody said that it is small.
const {serious,...unsaid}=found;
for(const level of [unsaid,...[null,'','false','low',0].map(serious=>({...found,serious}))]){
 same(with_(level).findings[0].serious,true); same(left(with_(level)),['1-astra-1 is not marked'],JSON.stringify(level));
}
// The owner was asked about a small one, so a fix of it is rechecked too.
const asked=R.addMark(with_(found),'1-astra-1',mark('declined','because','card'));
same(left(asked),[]);
const tried=R.addMark(asked,'1-astra-1',mark('fixed',''));
same(left(tried),['1-astra-1 is marked fixed but not rechecked']);
// And when the fix failed, that is not small either.
same(open(R.addReview(R.newRound(tried,at('b')),2,done(a,{kind:'fixes'}),[{...found,key:'1-astra-1',breaks:'It still does.'}]),'b','text',[a]),['2-astra-1 is not marked']);
// Nobody said that a misfit on personal work is small.
const misfit={key:'fits',where:'',breaks:'It does not fit the approved request: no.',serious:false};
same(left(with_(found,misfit)),['1-astra-2 is not marked']);
assert.match(left(R.addMark(with_(misfit),'1-astra-1',mark('declined')))[0],/Ask astra once/);
same(left(R.addMark(with_(misfit),'1-astra-1',{...mark('declined'),confirmation:{reviewer:a.name,model:a.model,agreed:true,reason:'Checked'}})),[]);
// A small repeat of a serious one, and a small word that its fix failed, are serious.
const fixed=R.newRound(R.addMark(with_(risk),'1-astra-1',mark('fixed','')),at('b'));
for(const item of [found,{...found,key:'1-astra-1',breaks:'It still does.'}]) same(open(R.addReview(fixed,2,done(a,{kind:'fixes'}),[item]),'b','text',[a]),['2-astra-1 is not marked']);
""")

    def test_a_fix_needs_a_later_round(self):
        self.check(r"""
let record=R.addReview(R.addReview(R.newRound(empty,at('a')),1,done(a),[risk]),1,done(b),[]);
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
record=R.addReview(record,2,done(b,{kind:'fixes'}),[{...risk,breaks:'Still broken.'}]);
same(open(record,'b'),['2-nova-1 is not marked']);
// Marked fixed without a new commit: the same head gets another round.
record=R.newRound(R.addMark(record,'2-nova-1',mark('fixed','')),at('b'));
assert.equal(record.rounds.length,3);
same(R.assignment(record,a).fixed.map(f=>f.id),['2-nova-1']);
""")

    def test_a_reviewer_that_never_finished_reads_the_whole_change(self):
        self.check(r"""
let record=R.addReview(R.newRound(empty,at('a')),1,done(a),[found]);
record=R.newRound(R.addMark(record,'1-astra-1',mark('fixed','')),at('b'));
assert.equal(R.assignment(record,a).since.head,'a'.repeat(40));
assert.equal(R.assignment(record,b).since,undefined);
same(R.assignment(record,b).fixed.map(f=>f.id),['1-astra-1']);
// A changed intent starts everyone again.
record=R.newRound(R.addReview(record,2,done(a),[]),at('b','new'));
assert.equal(R.assignment(record,a).since,undefined);
same(R.lineKeys(intent,'# Rules\n## 1. Small\n### 1. Not one\n## 2. Fast\n## Notes\n## 3. Clear\n'),
 ['line-1','line-2','exclusion-1','principle-1','principle-2','principle-3']);
assert.throws(()=>R.lineKeys(intent,'# Rules'),/No numbered headings/);
""")

    def test_answers_to_one_round_add_up(self):
        self.check(r"""
const start=R.newRound(empty,at('a'));
same([start.rounds[0],undefined,undefined,undefined],[R.askedRound(start,1,at('a')),R.askedRound(start,1,at('b')),R.askedRound(start,1,at('a','other')),R.askedRound(null,1,at('a'))]);
const half=R.addReview(start,1,done(a,{skipped:['line-2'],fits:false,fitsReason:'It drops line 2.'}),[risk]);
same(open(half,'a','text',[a]),['astra has not finished and skipped line-2','1-astra-1 is not marked',
 'one reviewer says #7 does not fit (It drops line 2.). Run change settle 7 1-astra-fits with fixed, wrong or cut']);
assert.equal(R.assignment(R.newRound(half,at('b')),a).since,undefined,'it reads the whole change again');
const slow={...found,breaks:'It is slow.'};
const whole=R.addReview(half,1,done(a),[found,slow]);
same(whole.findings.map(f=>[f.id,f.breaks]),[['1-astra-1',found.breaks],['1-astra-fits','It drops line 2.'],['1-astra-2',slow.breaks]]);
same(whole.rounds[0].reviewers.map(x=>[x.skipped,x.fits,x.fitsReason]),[[[],false,'It drops line 2.']]);
same(R.addReview(whole,1,done(a,{skipped:['line-1']}),[]),whole,'a later answer never undoes a finished one');
""")

    def test_verdict_requires_a_boolean_and_an_explanation(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/workflow_clients"))
        try:
            from reviewer_read import verdict
        finally:
            sys.path.pop(0)
        for invalid in [{}, {"agreed": "false", "reason": "No"}, {"agreed": True, "reason": " "}]:
            with self.assertRaises(ValueError):
                verdict(invalid)
        self.assertEqual(verdict({"agreed": False, "reason": " No "}), {"agreed": False, "reason": "No"})

    def test_saved_refusals_survive_review_changes(self):
        self.check(r"""
const round={type:'round',...at('a')}, id='1-astra-fits';
const report=(reason,skipped=[])=>({type:'answer',round:1,reviewer:done(a,{fits:false,fitsReason:reason,skipped}),findings:[]});
const entry=answer=>({type:'mark',id,mark:answer});
const refusal=entry({...mark('declined'),confirmation:{reviewer:a.name,model:a.model,agreed:false,reason:'Evidence missing'}});
const listed=(comment,card)=>entry({...mark('follow-up','deferred',card),cut:{impact:'proof',list:'TASK-8',loss:'Proof',recommendation:'Wait',comment}});
const replay=rows=>R.replay(empty.repo,7,rows);
const reason='Missing proof';
const saved=[round,report(reason,['line-2']),refusal];
const changed=report(reason+' and another gap');
const sequences=[
 [report(reason)], [{type:'lock',run:'review'}], [entry(mark('fixed'))],
 [listed('pending','asking')], [listed('pending','card')], [listed('7','card')],
 [{type:'answer',round:1,reviewer:done(b,{fits:false,fitsReason:reason}),findings:[]}],
];
for(const next of sequences){
 for(const rows of [[...saved,...next],[...saved,...next,changed]]){
  const record=replay(rows);
  assert.equal(record.refusals?.[id]?.confirmation.reason,'Evidence missing',reason);
  assert(!replay(rows.filter(row=>row!==refusal)).refusals?.[id]);
  assert.throws(()=>R.addMark(record,id,mark('declined')),/disagreed/);
  if(!record.marks[id]) assert(open(record).some(message=>message.includes('disagreed')));
 }
}
const reportsByRound=[[8,4,4,5,4,4,3,8,11,4],[4,2]];
const expansions=reportsByRound.flatMap((rounds,attempt)=>rounds.flatMap((count,round)=>
 Array.from({length:count},(_,i)=>report('Additional reason '+[attempt,round,i].join('-')))));
const held=[...saved,...expansions];
assert.throws(()=>R.addMark(replay(held),id,mark('declined')),/disagreed/);
const repaired=[...held,entry(mark('fixed'))];
assert(open(replay(repaired)).some(s=>s.includes('fixed but not rechecked')));
const cleared=replay([...repaired,{type:'round',...at('b')},...[a,b].map(seat=>({type:'answer',round:2,reviewer:done(seat),findings:[]}))]);
same(open(cleared,'b'),[]);
assert(cleared.refusals[id]);
""")

    def test_distinct_reviewers_repeat_in_different_rounds(self):
        self.check(r"""
for(const key of ['line-1','principle-1']){
 const original=R.addReview(R.newRound(empty,at('a')),1,done(a),[{...found,key}]);
 const repeat={...found,key:'1-astra-1'};
 const first=R.addReview(R.newRound(original,at('b')),2,done(b),[repeat]);
 const early=R.addMark(first,'2-nova-1',mark('declined'));
 const later=R.newRound(early,at('c'));
 const single=R.addReview(later,3,done(b),[repeat]);
 assert(!single.findings.some(R.needsConfirmation));
 const both=R.addReview(later,3,done(a),[repeat]);
 same(both.findings.filter(R.needsConfirmation).map(f=>f.id),['2-nova-1','3-astra-1']);
 for(const id of ['2-nova-1','3-astra-1']) assert(open(both,'c').includes(id+' is not marked'));
 const fixed=R.addMark(first,'2-nova-1',mark('fixed'));
 assert.equal(R.addReview(R.newRound(fixed,at('c')),3,done(a),[repeat]).marks['2-nova-1'].mark,'fixed');
}
""")

    def test_second_repeat_reopens_a_premature_dismissal(self):
        self.check(r"""
for(const [key,kind] of [['line-1','declined'],['principle-1','declined'],['principle-1','follow-up']]){
 const original=R.addReview(R.newRound(empty,at('a')),1,done(a),[{...found,key}]);
 const repeat={...found,key:'1-astra-1'};
 const first=R.addReview(R.newRound(original,at('b')),2,done(a),[repeat]);
 const one='2-astra-1';
 assert(!R.needsConfirmation(first.findings.at(-1)));
 const early=R.addMark(first,one,mark(kind));
 const both=R.addReview(early,2,done(b),[repeat]);
 assert(R.needsConfirmation(both.findings.at(-1)));
 assert(open(both,'b').includes(one+' is not marked'));
 const confirmation={reviewer:a.name,model:a.model,agreed:false,reason:'No evidence'};
 const held=R.addMark(both,one,{...mark('declined'),confirmation});
 assert(open(held,'b').some(reason=>reason.includes('disagreed')));
 assert.deepEqual(R.addMark(held,one,mark('fixed')).refusals[one].confirmation,confirmation);
}
""")

    def test_a_repeat_never_lowers_a_serious_finding(self):
        self.check(r"""
const start=R.newRound(empty,at('a'));
const add=(record,seat,...items)=>R.addReview(record,record.rounds.length,done(seat),items);
const all=record=>record.findings.map(f=>[f.id,f.serious]);
let up=R.addMark(add(start,a,found),'1-astra-1',mark('follow-up'));
up=add(up,a,risk);
same(all(up),[['1-astra-1',false],['1-astra-2',true]]);
assert(open(up).includes('1-astra-2 is not marked'),'the earlier mark does not cover it');
assert.throws(()=>R.addMark(up,'1-astra-2',mark('follow-up')),/Add --owner/);
same(all(add(up,a,found,risk)),all(up),'both are repeats now');
const down=add(start,a,risk);
same(all(add(down,a,found)),[['1-astra-1',true]]);
same(all(add(down,b,found)),[['1-astra-1',true],['1-nova-1',true]],'nor from another reviewer');
const later=R.newRound(R.addMark(down,'1-astra-1',mark('fixed','')),at('b'));
// The ID of a repeat stands for the serious finding too.
const named=R.newRound(R.addMark(R.addMark(up,'1-astra-1',mark('fixed','')),'1-astra-2',mark('fixed','')),at('b'));
same(all(add(named,b,{...found,key:'1-astra-1',breaks:'Not fixed.'})).slice(2),[['2-nova-1',true]]);
same(all(add(later,b,found,{...found,key:'1-astra-1',breaks:'Not fixed.'},{...found,breaks:'New.'})).slice(1),[['2-nova-1',true],['2-nova-2',true],['2-nova-3',false]]);
""")

    def test_a_fault_that_was_already_there_holds_nothing_up(self):
        self.check(r"""
const old={...risk,already:true}, start=R.newRound(empty,at('a'));
const one=R.addReview(start,1,done(a),[old]);
same(open(one,'a','text',[a]),[]);
same(R.addReview(one,1,done(a),[old]).findings.length,1,'a repeat adds nothing');
// Somebody who says that this change did it still holds it up, and a card for the owner does too.
same(open(R.addReview(one,1,done(a),[risk]),'a','text',[a]),['1-astra-2 is not marked']);
same(open(R.addReview(one,1,done(b),[risk]),'a','text',[a,b]),['1-nova-1 is not marked']);
same(R.needsAnswer(one.findings[0],mark('declined','because','card')),true);
same(R.needsAnswer({...one.findings[0],key:'fits'}),true);
// It can be left for a follow-up without asking the owner.
same(R.leftOpen([R.addMark(one,'1-astra-1',mark('follow-up','AGENT-1'))]),['Faults from before this change. Give each one to somebody to repair:','#7 (serious, already so before): It loses a space. (AGENT-1)']);
same(R.leftOpen([one],true),[]);
same([{},{serious:true},{already:true},old].map(R.noted),['','serious','already so before','serious, already so before']);
""")

    def test_only_an_empty_answer_to_when_it_occurs_drops_a_finding(self):
        self.check(r"""
const rows=[{},{happens:''},{happens:' \n'},{happens:'Somebody saves twice.'}].map((extra,i)=>({...found,breaks:'Finding '+i+'.',serious:true,...extra}));
same(rows.map(R.madeUp),[false,true,true,false]);
const record=R.replay(intent.repo,7,[{type:'round',...at('a')},{type:'answer',round:1,reviewer:done(a),findings:rows}]);
same(record.findings.map(f=>[f.id,f.breaks]),[['1-astra-1','Finding 0.'],['1-astra-2','Finding 3.']]);
same(open(record,'a','text',[a]),['1-astra-1 is not marked','1-astra-2 is not marked']);
same(R.leftOpen([record]),['Findings nobody marked:','#7 (serious): Finding 0.','#7 (serious): Finding 3.']);
// It says so later, or takes it back later: what counts once stays.
const later=R.addReview(record,1,done(a),[{...rows[1],happens:'Somebody saves an empty file.'},{...rows[3],happens:''}]);
same(later.findings.map(f=>f.breaks),['Finding 0.','Finding 3.','Finding 1.']);
""")

    def test_claimed_lines(self):
        self.check(r"""
const claims=body=>R.claimedLines(body,7);
same(claims('Closes #1\r\nCovers: 1, 5,7\r\nPlane: A-1'),[1,5,7]);
for(const body of ['','Covers:','Covers: 8','Covers: 0, 1','Covers: 1, 99','Covers: 1 and 5','Covers: 1, 5.','Covers: 1,,5','Covers: line 1','Covers: 1\nCovers: 2','Covers: 1\nCovers: words','It Covers: 1'])
 same(claims(body),[],body);
""")

    def test_which_model_name_counts_as_the_configured_one(self):
        self.check(r"""
const gemini='gemini-3-pro', other='gpt-6';
for(const [model,executed,want] of [
 [other,other,true],[gemini,gemini,true],...['low','medium','high','xhigh'].map(effort=>[gemini,gemini+'-'+effort,true]),
 [other,other+'-high',false],[gemini,gemini+'-max',false],[gemini,'gemini-3-flash',false],[gemini,'gemini-3-flash-high',false],[gemini,'',false],[other,'',false],
]) assert.equal(R.matchesExecution(model,executed),want,model+' ran as '+executed);
""")

    def test_entries_add_up_to_the_record(self):
        self.check(r"""
const entries=[{type:'lock',run:'one'},{type:'round',...at('a')},{type:'answer',round:1,reviewer:done(a),findings:[found]},{type:'lock',run:'two'}];
const round={...at('a'),reviewers:[done(a,{answerRun:'one'})]}, finding={id:'1-astra-1',round:1,reviewer:'astra',...found};
same(R.replay(intent.repo,7,[]),{...empty,runs:[]});
const held=R.replay(intent.repo,7,entries);
assert.equal(held.lock,'two');
const partial=R.replay(intent.repo,7,[...entries.slice(0,2),entries[3],{...entries[2],reviewer:done(a,{skipped:['line-1']})}]);
const retry=R.assignment(R.newRound(partial,{...at('b'),look:'first',required:[a]}),a);
same(retry.before.answerRun,'two');
assert.equal(retry.since,undefined);
same([held.repo,held.pr,held.rounds,held.findings,held.marks,held.runs],[intent.repo,7,[round],[finding],{},['one','two']]);
const marked=R.replay(intent.repo,7,[...entries,{type:'mark',id:'1-astra-1',mark:mark('declined')}]);
assert.equal(marked.lock,undefined,'a mark ends the hold');
same([marked.rounds,marked.findings,marked.marks,marked.runs],[[round],[finding],{'1-astra-1':{...mark('declined'),round:1}},['one','two']]);
const id=finding.id, ask={type:'mark',id,mark:mark('declined','because','one')};
const withdrawn={card:'one',reason:'Sent by mistake.'};
const correction={type:'mark',id,mark:{...mark('declined'),withdrawn}};
const read=(...more)=>R.replay(intent.repo,7,[...entries,ask,...more]);
same(read(correction).marks[id],{...correction.mark,round:1});
same(R.addMark(read(),id,correction.mark).marks,read(correction).marks);
const again={type:'mark',id,mark:mark('declined','another reason','two')};
assert.throws(()=>R.addMark(read(again),id,correction.mark),/The owner was asked/);
assert.equal(read(again,correction).marks[id].card,'two');
assert.equal(read(correction,again).marks[id].card,'two');
""")

    def test_only_the_run_that_has_the_pr_may_go_on(self):
        self.check(r"""
R.mustHold({...empty,lock:'mine'},7,'mine');
for(const record of [{...empty,lock:'other'},empty,null]) assert.throws(()=>R.mustHold(record,7,'mine'),/no longer has #7/);
""")

    def test_a_doubt_is_one_serious_finding_per_reviewer_and_round(self):
        self.check(r"""
const no=(seat,why,extra={})=>done(seat,{fits:false,fitsReason:why,...extra});
const doubt=(n,seat,breaks)=>({id:n+'-'+seat.name+'-fits',round:n,reviewer:seat.name,key:'fits',where:'',breaks,serious:true});
const start=R.newRound(empty,at('a')), once=R.addReview(start,1,no(a,'It drops line 2.'),[found]);
same(once.findings.slice(1),[doubt(1,a,'It drops line 2.')]);
same(R.addReview(once,1,no(a,'It drops line 2.'),[found]),once,'a repeated answer adds nothing');
assert.throws(()=>R.addMark(once,'1-astra-fits',mark('follow-up')),/cut/);
// A new reason in the same round is not covered by the mark on the first one.
const more=R.addReview(R.addMark(R.addMark(once,'1-astra-fits',mark('declined')),'1-astra-1',mark('declined')),1,no(a,'It adds a page.'),[]);
same(more.findings.slice(1),[doubt(1,a,'It drops line 2. It adds a page.')]);
same(Object.keys(more.marks),['1-astra-1']);
// Nothing changed, so the doubt and its mark still stand.
const kept=R.addReview(R.newRound(R.addMark(once,'1-astra-fits',mark('declined')),at('b')),2,no(a,'It drops line 2.',{kind:'unchanged'}),[]);
same([kept.findings.length,Object.keys(kept.marks)],[2,['1-astra-fits']]);
// The finding review.ts gives on personal work stays as it is. One a reviewer calls so does not hide the doubt.
const own={key:'fits',where:'',breaks:'It does not fit the approved request: no.',serious:false};
same(R.addReview(start,1,no(a,'no'),[own]).findings,[{id:'1-astra-1',round:1,reviewer:'astra',...own}]);
same(R.addReview(start,1,no(a,'no'),[{...own,happens:''}]).findings,[doubt(1,a,'no')]);
""")

    def test_when_the_owner_is_asked_whether_the_work_fits(self):
        self.check(r"""
const no=(seat,why='It drops line 2.')=>done(seat,{fits:false,fitsReason:why});
const round=(record,head,text,...answers)=>answers.reduce((all,answer)=>R.addReview(all,all.rounds.length,answer,[]),R.newRound(record,at(head,text)));
const marks=(record,kind,...ids)=>ids.reduce((all,id)=>R.addMark(all,id,mark(kind)),record);
const key=record=>R.fitsQuestion(record)?.key.replace('land-fits-text-cartwmic/scratch#7-','');
const both=round(empty,'a','text',no(a),no(b)), asked='1-astra-fits-1-nova-fits';
const rows=[
 ['nobody',round(empty,'a','text',done(a),done(b)),undefined],
 ['one reviewer',round(empty,'a','text',no(a),done(b)),undefined],
 ['one reviewer twice',round(round(empty,'a','text',no(a),done(b)),'b','text',no(a),done(b)),undefined],
 ['two reviewers',marks(both,'declined','1-astra-fits','1-nova-fits'),asked],
 ['one of them fixed',round(marks(both,'fixed','1-astra-fits'),'b','text',done(a),no(b,'It drops line 2.')),asked+'-2-nova-fits'],
 ['one of them taken back',round(both,'b','text',done(a),{...no(b),kind:'unchanged'}),asked],
 ['one after the other',round(round(empty,'a','text',no(a),done(b)),'b','text',{...no(a),kind:'unchanged'},no(b)),'1-astra-fits-2-nova-fits'],
 ['both fixed',round(marks(both,'fixed','1-astra-fits','1-nova-fits'),'b','text',done(a),done(b)),undefined],
 ['both taken back',round(both,'b','text',done(a),done(b)),undefined],
 ['nobody read the new head yet',R.newRound(both,at('b')),asked],
 ['another approved text',round(both,'a','other',no(a),done(b)),undefined],
];
same(rows.map(([name,record])=>[name,key(record)]),rows.map(([name,,want])=>[name,want]));
""")

    def test_what_is_read_after_a_merge_has_serious_findings_first(self):
        self.check(r"""
const record=(pr,...rows)=>rows.reduce((r,[,,kind,reason],i)=>kind?R.addMark(r,'1-astra-'+(i+1),mark(kind,reason,'card')):r,
 R.addReview(R.newRound({...empty,pr},at('a')),1,done(a),rows.map(([breaks,serious])=>({...found,breaks,serious}))));
same(R.leftOpen([record(7,['Fixed.',true,'fixed','done'])]),[]);
const both=[
 record(7,['Small.',false,'declined','fine'],['Leak.',true,'follow-up','later'],['Unread.',false],['Loss.',true,'declined','checked']),
 record(8,['Cost.',true],['Slow.',false,'declined','rare'],['Typo.',false,'follow-up','next']),
];
same(R.leftOpen(both,true),['Findings left as they are:','#7 (serious): Loss. (checked)','Findings nobody marked:','#8 (serious): Cost.']);
same(R.leftOpen(both),[
 'Findings left as they are:','#7 (serious): Loss. (checked)',
 'Findings for a follow-up:','#7 (serious): Leak. (later)',
 'Findings nobody marked:','#8 (serious): Cost.',
 'Findings left as they are:','#7: Small. (fine)','#8: Slow. (rare)',
 'Findings for a follow-up:','#8: Typo. (next)',
 'Findings nobody marked:','#7: Unread.',
]);
""")

    def test_a_solved_doubt_is_only_counted_after_a_merge(self):
        self.check(r"""
const no=(seat,why)=>done(seat,{fits:false,fitsReason:why});
const round=(record,head,found,...answers)=>answers.reduce((all,answer,i)=>R.addReview(all,all.rounds.length,answer,i?[]:found),R.newRound(record,at(head)));
const marks=(record,kind,card,...ids)=>ids.reduce((all,id)=>R.addMark(all,id,{...mark(kind,'because',card),...(kind==='follow-up'?{cut:{impact:'noticeable',loss:'missing line',recommendation:'wait',list:'TASK-8',comment:'1'}}:{})}),record);
const left='Findings left as they are:', count=n=>'#7: '+n+' solved doubt'+(n>1?'s':'')+' about the fit left out. Read with: change settle 7';
const both=(record,coordinator,main)=>{ same(R.leftOpen([record]),coordinator); same(R.leftOpen([record],true),main); };
// astra holds its doubt over two rounds and nova takes its own back. A finding that is no doubt stays.
const one=marks(round(empty,'a',[risk],no(a,'It drops line 2.'),no(b,'It adds a page.')),'declined','','1-astra-1','1-astra-fits','1-nova-fits');
const two=marks(round(one,'b',[],no(a,'It still drops line 2.'),done(b)),'declined','','2-astra-fits');
const real='#7 (serious): '+risk.breaks+' (because)', held='#7 (serious): It still drops line 2. (because)';
both(two,[left,real,held,count(2)],[left,real,held]);
// All are solved: Main gets nothing, and the Coordinator the number.
const doubts=marks(round(empty,'a',[],no(a,'It drops line 2.'),no(b,'It adds a page.')),'declined','','1-astra-fits','1-nova-fits');
both(round(doubts,'b',[],done(a),done(b)),[count(2)],[]);
// One left for later stays. A card of its own changes nothing: taken back is solved, and still held is not.
const asked=marks(marks(round(empty,'a',[],no(a,'It drops line 2.'),no(b,'It adds a page.')),'follow-up','card','1-astra-fits'),'declined','card','1-nova-fits');
both(round(asked,'b',[],done(a),done(b)),['Findings for a follow-up:','#7 (serious): It drops line 2. (because)',count(1)],[]);
const kept=marks(round(doubts,'b',[],no(a,'It still drops line 2.'),done(b)),'declined','card','2-astra-fits');
both(kept,[left,held,count(2)],[left,held]);
""")

    def test_which_finding_repeats_a_fault_the_owner_refused(self):
        self.check(r"""
const no=(seat,why)=>done(seat,{fits:false,fitsReason:why});
const round=(record,head,found,...answers)=>answers.reduce((all,answer,i)=>R.addReview(all,all.rounds.length,answer,i?[]:found),R.newRound(record,at(head)));
const card=(record,...ids)=>ids.reduce((all,id)=>R.addMark(all,id,mark('declined','because','card')),record);
const one=card(round(empty,'a',[],no(a,'It drops line 2.')),'1-astra-fits');
const next=why=>R.askedBefore(round(one,'b',[],no(a,why)));
// The reviewer names the old doubt or says the same. Anything else it doubts is a new one, in the round that checks the repair too.
same(next('1-astra-fits: line 2 is still not there.'),[{id:'2-astra-fits',before:['1-astra-fits']}]);
same(next('It drops line 2.'),[{id:'2-astra-fits',before:['1-astra-fits']}]);
same(next('Line 2 is back, but it adds a page.'),[]);
// On personal work the misfit is a finding with words of its own before the reason.
const risky=R.addMark(round(empty,'a',[risk],done(a)),'1-astra-1',mark('declined','because','card'));
const personal=why=>R.askedBefore(round(risky,'b',[{key:'fits',where:'',breaks:'It does not fit the approved request: '+why,serious:false}],no(a,why)));
same(personal('1-astra-1: it still loses it.'),[{id:'2-astra-1',before:['1-astra-1']}]); same(personal('It adds a page.'),[]);
// The owner's newest answer counts, whichever ID he read it under. A card without an answer hides no other one.
const third=round(card(round(one,'b',[],no(a,'1-astra-fits: not there.')),'2-astra-fits'),'c',[],no(a,'2-astra-fits: missing.'));
const refusals=async(...said)=>(await R.refusedBefore(third,key=>Promise.resolve(said.map(([choice,time],i)=>choice&&{id:i+1,choice,answeredAt:'2026-12-24T0'+time+':00:00Z'}).find(card=>card&&key===R.markKey(third,card.id+'-astra-fits'))??null))).map(({id,before})=>id+' '+before);
same(await refusals(),[]);
same(await refusals(['reject',1]),['2-astra-fits 1-astra-fits','3-astra-fits 1-astra-fits']);
same(await refusals(['reject',2],['approve',1]),['2-astra-fits 1-astra-fits','3-astra-fits 1-astra-fits']);
same(await refusals(['reject',1],['approve',2]),[]);
same(await refusals(['approve',1],['reject',2]),['3-astra-fits 2-astra-fits']);
""")

    def test_what_a_reviewer_is_told(self):
        self.check(r"""
const {brief}=loadScenarioTs(path.join(wfDir,'review.ts'));
const sent=(job={},hints=[],covers=[],examples)=>brief({repo:intent.repo,projectPath:'/a repo',pr:7},{head:'h1',fork:'f1',bar:'shared',intent:{...intent,examples}},
 {seat:{...a,label:'Astra'},kind:'full',from:'f1',conflict:false,fixed:[],...job},['line-1','line-2','exclusion-1','principle-1','principle-2'],'/rules.md',hints,covers);
const has=(text,...parts)=>{ for(const part of parts) assert(text.includes(part),part+' is missing in:\n'+text); };
const lacks=(text,...parts)=>{ for(const part of parts) assert(!text.includes(part),part+' is in:\n'+text); };
const again='This change was reviewed before.', only='Judge only the fixes: this diff', whole='with a conflict, so read the whole diff';
const claim='The author says this PR covers', hint='Look at price.py.', last='Last time you said it does not fit:';
const fixed=[{id:'1-astra-1',...found,serious:true},{id:'1-astra-2',...found,where:'other:2',breaks:'It is slow.'}];
const full=sent({},[hint]);
has(full,'owner-calls.md','Report every unexplained cut to a claimed line, including small ones','Never quote private answers');
has(full,'weaken safety or agreed proof, remove an outcome the owner would notice','stop the main use, if you cannot tell, or if the fault was there before this change');
has(full,'happens (what somebody does in normal use so that it occurs)','Empty means dropped','stand-ins','a thing we do not have','a reply nobody has seen');
has(full,'Seat: Reviewer Astra\nJob: '+intent.plane.slice(7)+'\nBar: cartwmic/scratch = shared','#7 at h1.','git -C "/a repo" diff f1 h1','line-2: 2. Two.','exclusion-1: None.',
 'principle-1, principle-2: the numbered sections of /rules.md','what would break for a user','one for every key above','Hints from a small model. They may be wrong.\n'+hint);
lacks(full,again,claim,last,'the ID of a listed finding');
lacks(sent(),'Hints');
has(full,'where (file:line, and every other place where the same cause does harm)','one finding for one cause',
 'already (true if the version before this change does just the same: check with git -C "/a repo" show f1:<path>.','False if an approved line promises to repair it');
const answered=[{id:'1-nova-1',...found,mark:'declined',reason:'price.py:1 keeps it.'},{id:'1-nova-2',...found,breaks:'It is slow.',mark:'follow-up'}];
for(const kind of ['full','fixes']){
 has(sent({kind,answered}),'Already answered on this change, by the lead or the owner. Do not report one of these again, in other words either, unless its answer is wrong or this diff makes it so.',
  '\n1-nova-1: price.py:1 It loses a space. Answer: declined, price.py:1 keeps it.\n1-nova-2: price.py:1 It is slow. Answer: follow-up\n');
 lacks(sent({kind,answered:[]}),'Already answered');
}
const fixes=sent({kind:'fixes',fixed},[hint]);
const proof='Checked saving.\nThe other path still works.';
for(const kind of ['full','fixes']){
 const explained=sent({kind,fixed:[{...fixed[0],reason:proof}]});
 has(explained,'verify independently',JSON.stringify(proof),'It loses a space.');
 const large=sent({kind,fixed:[{...fixed[0],reason:'x'.repeat(120000)}]});
 has(large,'change settle 7','Verify independently');
 assert(large.length<110000);
}
has(fixes,again+' '+only+' and the findings below, which the author marked fixed.','\n1-astra-1: price.py:1 It loses a space. (serious)\n1-astra-2: other:2 It is slow.\n',
 'the ID of a listed finding','one for each finding the author marked fixed, with its ID as the key','say in breaks what the repair has to cover, not one more example');
lacks(fixes,'Hints',hint,'one for every key above',whole);
has(sent({kind:'fixes'}),again+' '+only+'.');
const conflict=sent({kind:'fixes',fixed,conflict:true});
has(conflict,again+' Main was merged in since then '+whole+' and the findings below'); lacks(conflict,only);
// The owner's sentences come right after the three header lines, on every read.
const starts=(job,ask)=>{ const text=sent(job,[],[],['You see the price.']), top='Seat: Reviewer Astra\nJob: '+intent.plane.slice(7)+'\nBar: cartwmic/scratch = shared\nWhat the owner will be able to do. '+ask+':\nYou see the price.\n';
 assert(text.startsWith(top),'the brief does not start with the sentences:\n'+text); lacks(sent(job),'What the owner will be able to do'); };
for(const job of [{},{kind:'fixes',conflict:true}]) starts(job,'Report a sentence this PR should deliver that has no test proving it');
starts({kind:'fixes'},'Judge the fixes against it');
has(sent({},[],[1,2]),claim+' approved line-1, line-2. This is a claim, not a fact.');
for(const kind of ['full','fixes']){
 has(sent({kind}),'A defect or a gap in the work is a finding, not a misfit. Set fits to false only if the work does something the owner did not approve, breaks an exclusion, or leaves out an approved line it claims. Say what does not fit in fitsReason, in one plain sentence that the owner can read on its own.');
 const before=done(a,{fits:false,fitsReason:'It drops line 2.'}), repeat='Say it again';
 has(sent({kind,before}),last+' It drops line 2.'); lacks(sent({kind,before,settled:''}),repeat);
 has(sent({kind,before,settled:'The lead says no. '+repeat+' if so.'}),last+' It drops line 2. The lead says no. '+repeat+' if so.');
 lacks(sent({kind,before:done(a)}),last);
}
""")

    def test_writes_at_the_same_time_are_all_kept(self):
        self.check(r"""
const {addEntry,readRecord}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
const {spawn}=require('node:child_process');
const count=60;
const items=Array.from({length:2*count},(_,i)=>({...found,breaks:'Finding '+i+'.'}));
// One process adds marks or answers, one after another, as soon as it is told to.
const worker=`
const [,harness,kind,from]=process.argv, fs=require('node:fs');
const {addEntry}=require(harness+'/workflow_clients/land-io.ts'), R=require(harness+'/change/review.ts');
const add={mark:(r,i)=>({type:'mark',id:'1-astra-'+(i+1),mark:${JSON.stringify(mark('declined'))}}),
 answer:(r,i)=>({type:'answer',round:1,reviewer:{...${JSON.stringify(done(a))},name:'late'+from},findings:[{...${JSON.stringify(found)},breaks:'Late '+i}]})}[kind];
console.log('ready'); if(!fs.readFileSync(0).length) process.exit(1);
for(let i=Number(from);i<Number(from)+${count};i++) addEntry('${intent.repo}',7,r=>add(r,i));`;
for(const kinds of [['mark','answer'],['answer','answer'],['mark','mark']]){
 fs.rmSync(path.join(tmpState,'coordinator/reviews'),{recursive:true,force:true});
 addEntry(intent.repo,7,()=>({type:'round',...at('a')}));
 addEntry(intent.repo,7,()=>({type:'answer',round:1,reviewer:done(a),findings:items}));
 const running=kinds.map((kind,i)=>{
  const child=spawn(process.execPath,['-e',worker,harnessDir,kind,String(i*count)],{stdio:['pipe','pipe','inherit']});
  const ended=new Promise(resolve=>child.on('close',resolve));
  return {child,ended,ready:Promise.race([new Promise(resolve=>child.stdout.once('data',resolve)),ended.then(code=>fail('a writer ended early: '+code))])};
 });
 await Promise.all(running.map(x=>x.ready)); for(const {child} of running) child.stdin.end('go');
 same(await Promise.all(running.map(x=>x.ended)),[0,0]);
 const record=readRecord(intent.repo,7);
 const of=kind=>kinds.filter(x=>x===kind).length*count;
 same([Object.keys(record.marks).length,record.findings.length-items.length],[of('mark'),of('answer')],kinds.join(' and '));
}
""")

    def test_a_record_that_cannot_be_read_is_an_error(self):
        self.check(r"""
const {addEntry,readRecord,actionLines}=globals.__loadHarnessFile('workflow_clients/land-io.ts');
const reviews=path.join(tmpState,'coordinator/reviews'), dir=path.join(reviews,'cartwmic-scratch-7');
same([readRecord(intent.repo,7),actionLines()],[null,[]]);
addEntry(intent.repo,7,()=>({type:'round',...at('a')}));
addEntry(intent.repo,7,()=>({type:'answer',round:1,reviewer:done(a),findings:[risk]}));
addEntry(intent.repo,7,()=>({type:'mark',id:'1-astra-1',mark:mark('fixed','')}));
// A fix marked after a round opened was not part of what that round read.
addEntry(intent.repo,7,()=>({type:'round',...at('b')}));
addEntry(intent.repo,7,()=>({type:'mark',id:'1-astra-1',mark:mark('fixed','')}));
const record=readRecord(intent.repo,7);
same([record.rounds.length,record.marks['1-astra-1'].round],[2,2]);
// A stored mark counts even when a later rule would refuse it, so the rest stays readable.
addEntry(intent.repo,7,()=>({type:'mark',id:'1-astra-1',mark:mark('declined','')}));
assert(open(readRecord(intent.repo,7),'b').includes('1-astra-1 is declined without a reason'));
fs.renameSync(path.join(dir,'2.json'),path.join(dir,'kept'));
assert.throws(()=>readRecord(intent.repo,7),/2\.json cannot be read: ENOENT/,'a missing entry');
fs.writeFileSync(path.join(dir,'2.json'),'{"type":');
assert.throws(()=>readRecord(intent.repo,7),/2\.json cannot be read/,'half an entry');
fs.rmSync(path.join(tmpState,'coordinator'),{recursive:true}); fs.writeFileSync(path.join(tmpState,'coordinator'),'');
assert.throws(()=>readRecord(intent.repo,7),/ENOTDIR/); assert.throws(()=>actionLines(),/ENOTDIR/);
""")

    def test_owner_questions_name_the_exact_risk(self):
        self.check(r"""
let record=R.addReview(R.newRound(empty,at('a')),1,done(a,{fits:false,fitsReason:'It drops\nline 2.'}),[found]);
record=R.addReview(record,1,done(b,{fits:false,fitsReason:'It adds a page.'}),[]);
const ask=R.markQuestion(record,'1-astra-1',mark('declined'));
assert.match(ask.key,/^land-finding-cartwmic\/scratch#7-1-astra-1-2026/);
assert.match(ask.decision,/It loses a space\. Why: because/);
assert.notEqual(ask.key,R.markQuestion(record,'1-astra-1',{...mark('declined'),at:'2026-12-22T00:00:01Z'}).key,'asking again is a new card');
const fits=R.fitsQuestion(record);
assert.equal(fits.key,R.fitsKey(record)+'1-astra-fits-1-nova-fits');
assert.equal(fits.decision,'Merge this change although a reviewer says it does not fit what you approved? '+
 'Reviewer astra says: It drops line 2. Reviewer nova says: It adds a page.');
// A round later one reviewer took its doubt back and the other gave a new one. The owner reads that one and the lead's reason.
record=R.newRound(record,at('b'));
record=R.addReview(record,2,done(a,{fits:false,fitsReason:'It drops line 3.'}),[]);
record=R.addReview(record,2,done(b),[]);
record=R.addMark(record,'2-astra-fits',mark('declined','Line 3 is in the next change.'));
const later=R.fitsQuestion(record);
assert.equal(later.key,R.fitsKey(record)+'1-astra-fits-1-nova-fits-2-astra-fits');
assert.equal(later.decision,'Merge this change although a reviewer says it does not fit what you approved? '+
 'Reviewer astra says: It drops line 3. Other doubts, solved, no longer raised or asked on their own card: 2.');
assert.equal(later.recommendation,'The lead would merge it. The reason: Line 3 is in the next change.');
""")


if __name__ == "__main__":
    unittest.main()
