#!/usr/bin/env python3
"""Stage 2: stream Claude Code transcripts once; per session compute turn durations split into
model time (api-request sent -> last assistant record of that request) and tool time (tool_use record -> tool_result record),
union of intervals, plus per-class tool-wait stats. Output: <out>/transcripts.json.
Dedup: every record by uuid (earliest file wins; files processed in order of first timestamp)."""
import json, os, re, sys, time, collections
from datetime import datetime, timezone

ROOT = os.path.expanduser("~/.claude/projects")
# The owner's first name as it appears in an answer notice; read at run time, never written down here. Unset: that rule is skipped.
OWNER = (os.environ.get("AUDIT_OWNER_NAME") or "").strip().lower()
RE_TS = re.compile(r'"uuid":"([^"]+)","timestamp":"([^"]+)"')
RE_API = re.compile(r'^\{"type":"api-request","sessionId":"[^"]+","id":"([^"]+)","timestamp":"([^"]+)"')
RE_TUID = re.compile(r'"tool_use_id":"(toolu_[A-Za-z0-9_]+)"')
RE_SEAT = re.compile(r"Seat:\s*([A-Za-z]+)")


def pts(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + (
        float("0" + s[19:-1]) if len(s) > 20 and s[19] == "." else 0.0)


def union(iv):
    iv = sorted(i for i in iv if i[1] > i[0])
    tot = 0.0
    cs = ce = None
    for s, e in iv:
        if cs is None:
            cs, ce = s, e
        elif s <= ce:
            ce = max(ce, e)
        else:
            tot += ce - cs
            cs, ce = s, e
    if cs is not None:
        tot += ce - cs
    return tot


BASH_CLASSES = [
    ("ci_watch", re.compile(r"gh\s+run\s+(watch|view)|gh\s+pr\s+checks|--watch|gh\s+run\s+list")),
    ("kgate", re.compile(r"\bkgate\b")),
    ("run_and_wake", re.compile(r"run-and-wake")),
    ("heavy_gate", re.compile(r"heavy-gate")),
    ("sleep_poll", re.compile(r"^\s*(sleep|until |while )|\bsleep\s+\d")),
    ("ledger", re.compile(r"\bledger\b|pane-bin/")),
    ("gh_other", re.compile(r"\bgh\s")),
    ("git", re.compile(r"\bgit\b")),
    ("test_build", re.compile(r"\b(npm|pnpm|yarn|pytest|vitest|tsc|cargo|go\s+(test|build)|make|node|bun|journey)\b")),
    ("ssh_kube", re.compile(r"\b(ssh|kubectl|helm|ansible)\b")),
    ("python", re.compile(r"\bpython3?\b")),
]
FILE_TOOLS = {"Read", "Edit", "Write", "Grep", "Glob", "NotebookEdit"}


def tool_class(name, inp):
    if name == "Bash":
        cmd = (inp or {}).get("command") or ""
        bg = (inp or {}).get("run_in_background")
        for c, rx in BASH_CLASSES:
            if rx.search(cmd):
                return "bash:" + c + ("(bg-start)" if bg else ""), cmd[:90]
        return "bash:other" + ("(bg-start)" if bg else ""), cmd[:90]
    if name == "Agent" or name == "Task":
        return ("agent_fg" if not (inp or {}).get("run_in_background") else "agent_bg(start)"), str((inp or {}).get("description"))[:60]
    if name in FILE_TOOLS:
        return "file_tools", ""
    if name.startswith("mcp__"):
        parts = name.split("__")
        return "mcp:" + parts[-1], ""
    return name, ""


def prompt_class(text):
    h = text[:200]
    if h.startswith("[coordinator event"):
        m = re.search(r"source:\s*([\w-]+)", h)
        return "coord_event:" + (m.group(1) if m else "?")
    if h.startswith("[run-and-wake"):
        return "run_and_wake_done"
    if h.startswith("[ask #") or (OWNER and "answered by " + OWNER in h[:60].lower()):
        return "owner_answer"
    if h.startswith("Update on pull request"):
        return "pr_watch"
    if h.startswith("Delegated task node") or h.startswith("Background task completed"):
        return "child_or_bg_done"
    if h.startswith("Act as the") or h.startswith("Seat:"):
        return "brief"
    if h.startswith("From thread") or h.startswith("From the lead") or h.startswith("thread:"):
        return "agent_message"
    if h.startswith("<task-notification") or h.startswith("<system-reminder"):
        return "task_notification"
    return "other_user"


def first_ts(path):
    try:
        with open(path, "rb") as f:
            for i, l in enumerate(f):
                m = RE_TS.search(l[:20000].decode("utf8", "ignore"))
                if m:
                    return pts(m.group(2))
                if i > 60:
                    break
    except OSError:
        pass
    return 0.0


def scan(start, end, out):
    t0 = time.time()
    S = pts(start)
    E = pts(end)
    files = []
    for r, ds, fl in os.walk(ROOT):
        for f in fl:
            if f.endswith(".jsonl"):
                p = os.path.join(r, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_mtime >= S and (not os.environ.get('TM_ONLY') or os.environ['TM_ONLY'] in p):
                    files.append(p)
    files = sorted(files, key=first_ts)
    seen = set()
    sessions = []
    stats = collections.Counter()
    for fi, p in enumerate(files):
        is_sub = "/subagents/" in p
        sid = os.path.basename(p)[:-6]
        sess_dir = None
        if is_sub:
            sess_dir = p.split("/subagents/")[0].split("/")[-1]
        reqs = {}        # requestRef -> dict
        api_ts = {}
        tools = {}       # tool_use_id -> [class, t_use, t_res, hint]
        prompts = []     # (ts, text head)
        evs = []         # (ts) of every deduped assistant/user record
        cwd = None
        first_prompt_text = ""
        models = collections.Counter()
        try:
            fh = open(p, "rb")
        except OSError:
            continue
        with fh:
            for raw in fh:
                if raw.startswith(b'{"type":"api-request-') or raw.startswith(b'{"type":"queue') or not raw.startswith(b'{"'):
                    continue
                line = raw.decode("utf8", "ignore")
                if line.startswith('{"type":"api-request","'):
                    m = RE_API.match(line)
                    if m:
                        api_ts[m.group(1)] = pts(m.group(2))
                    continue
                head = line[:400]
                is_asst = '"message":{"model"' in head
                is_user = (not is_asst) and '"type":"user"' in head
                if not (is_asst or is_user):
                    continue
                m = RE_TS.search(line)
                if not m:
                    continue
                uu = m.group(1)
                h = hash(uu)
                if h in seen:
                    stats["dup_records"] += 1
                    continue
                seen.add(h)
                t = pts(m.group(2))
                if is_asst:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        stats["bad_json"] += 1
                        continue
                    msg = d.get("message") or {}
                    rr = d.get("requestRef") or msg.get("id")
                    rq = reqs.get(rr)
                    if rq is None:
                        rq = reqs[rr] = dict(first=t, last=t, model=msg.get("model"), noreq=d.get("requestRef") is None)
                    rq["last"] = max(rq["last"], t)
                    evs.append(t)
                    models[msg.get("model")] += 1
                    if cwd is None:
                        cwd = d.get("cwd")
                    c = msg.get("content")
                    if isinstance(c, list):
                        for b in c:
                            if isinstance(b, dict) and b.get("type") == "tool_use":
                                cl, hint = tool_class(b.get("name") or "?", b.get("input"))
                                tools[b.get("id")] = [cl, t, None, hint]
                else:
                    ids = RE_TUID.findall(line)
                    if ids and '"type":"tool_result"' in line:
                        for i in set(ids):
                            tt = tools.get(i)
                            if tt is not None and tt[2] is None:
                                tt[2] = t
                        evs.append(t)
                    else:
                        try:
                            d = json.loads(line)
                        except ValueError:
                            stats["bad_json"] += 1
                            continue
                        if d.get("isMeta"):
                            continue
                        c = (d.get("message") or {}).get("content")
                        if isinstance(c, list):
                            text = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
                        else:
                            text = c if isinstance(c, str) else ""
                        if not text.strip():
                            continue
                        prompts.append((t, text[:300]))
                        evs.append(t)
                        if not first_prompt_text:
                            first_prompt_text = text[:800]
        if not reqs:
            continue
        # fix request intervals
        ev_sorted = sorted(evs)
        rl = []
        for rr, q in reqs.items():
            ts_req = api_ts.get(rr)
            if ts_req is None or ts_req > q["first"]:
                # fallback: nearest earlier event; counted
                stats["req_fallback"] += 1
                import bisect
                i = bisect.bisect_left(ev_sorted, q["first"]) - 1
                ts_req = ev_sorted[i] if i >= 0 and ev_sorted[i] < q["first"] else q["first"]
            else:
                stats["req_api_ts"] += 1
            rl.append((ts_req, q["last"], q["model"]))
        rl.sort()
        tl = []
        long_tools = []
        tool_stats = collections.defaultdict(lambda: [0, 0.0, 0.0, 0])  # n, sum_s, max_s, unresolved
        for tid, (cl, tu, tr, hint) in tools.items():
            if tr is None:
                tool_stats[cl][3] += 1
                continue
            dur = max(0.0, tr - tu)
            ts_ = tool_stats[cl]
            ts_[0] += 1
            ts_[1] += dur
            ts_[2] = max(ts_[2], dur)
            tl.append((tu, tr, cl))
            if dur >= 30 and S <= tu < E:
                long_tools.append((cl, round(tu), round(dur, 1), hint))
        # turns
        prompts.sort()
        turns = []
        import bisect
        rl_starts = [r[0] for r in rl]
        tl.sort()
        tl_starts = [x[0] for x in tl]
        for i, (pt_, ptxt) in enumerate(prompts):
            nxt = prompts[i + 1][0] if i + 1 < len(prompts) else float("inf")
            a = bisect.bisect_left(rl_starts, pt_)
            b = bisect.bisect_left(rl_starts, nxt)
            c_ = bisect.bisect_left(tl_starts, pt_)
            d_ = bisect.bisect_left(tl_starts, nxt)
            rs = rl[a:b]
            ts = tl[c_:d_]
            if not rs and not ts:
                continue
            tend = max([r[1] for r in rs] + [x[1] for x in ts])
            tstart = pt_
            dur = tend - tstart
            mod = union([(r[0], r[1]) for r in rs])
            tool = union([(x[0], x[1]) for x in ts])
            busy = union([(r[0], r[1]) for r in rs] + [(x[0], x[1]) for x in ts])
            wait_tool = union([(x[0], x[1]) for x in ts if x[2] in WAIT_CLASSES or x[2].startswith(("bash:ci_watch", "bash:kgate", "bash:sleep", "bash:run_and_wake", "bash:heavy"))])
            turns.append([round(tstart, 3), round(dur, 2), round(mod, 2), round(tool, 2), round(busy, 2), len(rs), len(ts),
                          prompt_class(ptxt), round(wait_tool, 2)])
        if not turns:
            continue
        # seat
        m = RE_SEAT.search(first_prompt_text[:600])
        sessions.append(dict(sid=sid, file=p.replace(ROOT + "/", ""), sub=is_sub, parent=sess_dir, cwd=cwd,
                             seat_line=(m.group(1).lower() if m else None),
                             model=models.most_common(1)[0][0] if models else None,
                             first=round(min(r[0] for r in rl), 3), last=round(max([r[1] for r in rl] + [x[1] for x in tl]), 3),
                             nreq=len(rl), turns=turns,
                             tools={k: [v[0], round(v[1], 1), round(v[2], 1), v[3]] for k, v in tool_stats.items()},
                             long_tools=long_tools[:200], first_prompt=first_prompt_text[:160]))
        if fi % 200 == 0:
            print("scan", fi, "/", len(files), round(time.time() - t0), "s", file=sys.stderr, flush=True)
    res = dict(start=start, end=end, files=len(files), sessions=sessions, stats=dict(stats), took_s=round(time.time() - t0, 1))
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "transcripts.json"), "w") as f:
        json.dump(res, f)
    return res


WAIT_CLASSES = {"mcp:t3_thread_wait", "mcp:task_status", "mcp:t3_background_wait", "agent_fg", "Monitor", "ScheduleWakeup"}

if __name__ == "__main__":
    r = scan(sys.argv[1], sys.argv[2], sys.argv[3])
    print(len(r["sessions"]), "sessions", r["files"], "files", r["stats"], r["took_s"], "s")
