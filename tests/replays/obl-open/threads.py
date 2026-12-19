"""Create isolated offline recipients through the server and check both are empty."""
import os, re, json, shutil, subprocess, sys, uuid
binary, base, port, ops = sys.argv[1:]
env = dict(os.environ)
wd = env["HOME"]
def cli(*a):
    return subprocess.run([binary, *a, "--base-dir", base], env=env, cwd=wd, capture_output=True, timeout=25, text=True)
pr = os.path.join(wd, "scratch-project")
os.makedirs(pr, exist_ok=True)
add = cli("project", "add", pr, "--title", "isolated")
issued = cli("auth", "session", "issue", "--ttl", "5m", "--scope", "orchestration:read", "--scope", "orchestration:operate", "--token-only")
if issued.returncode != 0 or not issued.stdout.strip():
    print("FAIL no session token"); sys.exit(1)
if shutil.which("codex", path=env["PATH"]):
    print("FAIL codex on PATH"); sys.exit(1)
m = re.search(r"Added project (\S+)", add.stdout)
if not m:
    print("FAIL project add"); sys.exit(1)
projectId = m.group(1)
script = """
const {token,payload}=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
(async()=>{
  const r=await fetch('http://127.0.0.1:PORT/api/auth/websocket-ticket',{method:'POST',headers:{authorization:'Bearer '+token,'x-t3-orchestration-protocol':'2'}});
  if(!r.ok){console.log('ticket http',r.status);process.exit(1)}
  const {ticket}=await r.json();
  const ws=new WebSocket('ws://127.0.0.1:PORT/ws?orchestrationProtocol=2&wsTicket='+encodeURIComponent(ticket));

  ws.onerror=()=>{console.log('ws failed');process.exit(2)};
  ws.onopen=()=>ws.send(JSON.stringify({_tag:'Request',id:'1',tag:'orchestration.dispatchCommand',payload,headers:[]}));
  ws.onmessage=e=>{
    const m=JSON.parse(e.data);
    if(m._tag==='Exit'&&m.exit?._tag==='Success'){console.log('empty creation ok');ws.close();process.exit(0)}
    console.log('reply',JSON.stringify(m).slice(0,480));process.exit(1)
  }
})()
""".replace("PORT", port)
def make_thread(title, *, empty=True):
    dest = str(uuid.uuid4())
    payload = dict(type="thread.create", createdBy="agent", creationSource="mcp", commandId=str(uuid.uuid4()), threadId=dest, projectId=projectId, title=title, modelSelection=dict(instanceId="codex", model="offline"), runtimeMode="approval-required", interactionMode="default", branch=None, worktreePath=None)
    create = subprocess.run(["node", "-e", script], input=json.dumps(dict(token=issued.stdout.strip(), payload=payload)), cwd=wd, env=env, text=True, capture_output=True, timeout=15)
    if create.returncode != 0:
        print("FAIL create", title, create.returncode); sys.exit(1)
    if not empty:
        return dest
    shown = json.loads(cli("thread", "show", dest, "--messages", "50", "--json").stdout)
    if shown.get("messages") != []:
        print("FAIL not empty", title); sys.exit(1)
    return dest
coord = make_thread("Coordinator")
main = make_thread("Main")
os.makedirs(ops, exist_ok=True)
with open(os.path.join(ops, "coordinator-thread-id"), "w", encoding="utf8") as f:
    f.write(coord + "\n")
with open(os.path.join(ops, "main-thread-id"), "w", encoding="utf8") as f:
    f.write(main + "\n")
if os.path.basename(env["TMPDIR"]) == "ledger-exit":
    from concurrent.futures import ThreadPoolExecutor

    def handoff(i):
        dest = make_thread(f"constructed handoff {i}", empty=False)
        result = cli("thread", "send", dest, "Waiting for a reply from the other agent.")
        assert result.returncode == 0, "scratch message failed"
        return dest

    with ThreadPoolExecutor(2) as pool, open(os.path.join(ops, "handoffs"), "w") as out:
        for dest in pool.map(handoff, range(20)):
            print(dest, file=out)
