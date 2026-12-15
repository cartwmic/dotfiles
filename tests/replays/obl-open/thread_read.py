"""Check full thread schema, exact sent texts, ordering and thread identity."""
import sys, json, subprocess
t3bin, base, tid, n = sys.argv[1:5]
rest = sys.argv[5:]
expect_log = None
if rest[:1] == ["--expect"]:
    if len(rest) < 2:
        print("the sent-text capture is not named"); sys.exit(0)
    expect_log, rest = rest[1], rest[2:]
markers = rest
N = int(n)
# The pinned thread detail (orchestratorMcp.ts, OrchestratorMcpThreadDetail): 28 required keys and 12 optional keys. Only key names are ever printed.
REQUIRED = {"threadId": "str", "projectId": "str", "title": "str", "createdBy": "actor", "creationSource": "str", "status": "str", "latestRunId": "str|null", "activeRunId": "str|null", "providerInstanceId": "str", "model": "str", "runtimeMode": "str", "interactionMode": "str", "linkedPullRequest": "obj|null", "titleRegeneration": "obj|null", "branch": "str|null", "worktreePath": "str|null", "parentThreadId": "str|null", "relationshipToParent": "fork|subagent|null", "runCount": "int", "itemCount": "int", "pendingRequestCount": "int", "archived": "bool", "settled": "bool", "settledAt": "str|null", "snoozed": "bool", "snoozedUntil": "str|null", "createdAt": "str", "updatedAt": "str"}
OPTIONAL = {"link": "str", "pullRequests": "list", "pullRequestCount": "int", "openPullRequestCount": "int", "lastTitleRegeneration": "obj|null", "readOnly": "true", "delegatedFrom": "obj", "pendingQuestionRequestIds": "list", "pinned": "bool", "group": "obj", "blockedOnThreadWait": "bool", "pendingBackgroundTasks": "list"}
MSG_KEYS = {"role", "runId", "text"}
MSG_ROLES = ("user", "assistant", "system")
def kind_ok(kind, v):
    if kind == "str": return isinstance(v, str)
    if kind == "actor": return v in ("user", "agent", "system")
    if kind == "str|null": return v is None or isinstance(v, str)
    if kind == "int": return type(v) is int and v >= 0
    if kind == "bool": return type(v) is bool
    if kind == "obj": return isinstance(v, dict)
    if kind == "obj|null": return v is None or isinstance(v, dict)
    if kind == "list": return isinstance(v, list)
    if kind == "true": return v is True
    if kind == "fork|subagent|null": return v is None or v in ("fork", "subagent")
    return False
def thread_problems(t, want):
    if not isinstance(t, dict):
        return ["the thread is not an object"]
    probs = []
    for k in sorted(REQUIRED):
        if k not in t: probs.append("thread lacks required key " + k)
        elif not kind_ok(REQUIRED[k], t[k]): probs.append("thread key " + k + " has the wrong type")
    for k in sorted(OPTIONAL):
        if k in t and not kind_ok(OPTIONAL[k], t[k]): probs.append("thread key " + k + " has the wrong type")
    for k in sorted(t):
        if k not in REQUIRED and k not in OPTIONAL: probs.append("thread has unknown key " + str(k))
    if t.get("threadId") != want: probs.append("thread is not the requested thread")
    return probs
def read(k):
    r = subprocess.run([t3bin, "thread", "show", "--messages", str(k), "--json", tid, "--base-dir", base],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None, "read refused"
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return None, "read is not JSON"
    if not isinstance(d, dict) or not isinstance(d.get("thread"), dict) or not isinstance(d.get("messages"), list):
        return None, "read has no thread object or messages list"
    return d, ""
def messages_problems(msgs, k):
    probs = []
    if len(msgs) > k:
        probs.append("more than %d messages returned" % k)
    for m in msgs:
        if not isinstance(m, dict) or set(m.keys()) != MSG_KEYS:
            probs.append("a message does not have exactly role, runId, text"); break
        if m.get("role") not in MSG_ROLES or not isinstance(m.get("text"), str) or not (m.get("runId") is None or isinstance(m.get("runId"), str)):
            probs.append("a message field has the wrong type or value"); break
    return probs
def read_checked(k):
    d, why = read(k)
    if why:
        return None, [why]
    probs = thread_problems(d["thread"], tid)
    if "error" not in d:
        probs.append("the read has no error field")
    elif d["error"] is not None and not isinstance(d["error"], str):
        probs.append("the read error has the wrong type")
    return d, probs + messages_problems(d["messages"], k)
full, probs = read_checked(N)
if full is None:
    print(probs[0]); sys.exit(0)
msgs = full["messages"]
texts = [m["text"] if isinstance(m, dict) and isinstance(m.get("text"), str) else "" for m in msgs]
if expect_log is not None:
    # The sent texts for this thread, oldest first, from the capture of every send the shim logged (each send's temp copy holds its exact text).
    exp = []
    try:
        for line in open(expect_log, encoding="utf8"):
            p = line.split()
            if len(p) >= 3 and p[2] == tid:
                with open(p[0], "rb") as f:
                    exp.append(f.read().decode("utf8"))
    except (OSError, ValueError):
        probs.append("the sent-text capture is unreadable")
    if not exp and not probs:
        probs.append("no sends to this thread in the capture")
    for k in (1, 2, 50):
        part, pr = (full, []) if k == N else read_checked(k)
        if part is None:
            probs.append("--messages %d read failed" % k); break
        probs += pr
        got = [m["text"] if isinstance(m, dict) and isinstance(m.get("text"), str) else None for m in part["messages"]]
        if got != exp[-k:]:
            probs.append("--messages %d is not the newest %d sent texts (all of them when fewer), oldest first" % (k, k)); break
last = -1
for mk in markers:
    if not mk:
        probs.append("a marker is empty"); break
    hits = [i for i, t in enumerate(texts) if mk in t]
    if not hits:
        probs.append("a marker is not in the thread"); break
    if len(hits) > 1:
        probs.append("a marker is in the thread more than once"); break
    if hits[0] <= last:
        probs.append("markers are not oldest first"); break
    last = hits[0]
print("; ".join(probs) or "ok")
