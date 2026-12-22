"""Stage 2: join scan.sqlite with T3 and the review logs; measure rework and waste. Imported by rework_run.py."""
import bisect
import collections
import csv
import glob
import json
import os
import re
import sqlite3
import sys
import urllib.parse

from rework_common import (COMPLETE_FROM, REVIEW_ROOT, WINDOWS, QLog, classify_call, explicit_rerun, load_t3, norm_gate, seat_label, strict_gate)

sys.dont_write_bytecode = True

WAKE_SRC = {"run-and-wake", "task-notification", "delegated-done", "discord", "scheduled-wake", "agent-msg"}
TEMPLATED_HEADS = ("Reply with the single word", "You watch one long-running agent session", "Discord", "<task-notification", "[run-and-wake")
CATS = ["redone", "rebrief", "review_later", "rerun", "tool_error", "idle_wake", "poll", "wait"]   # exclusive priority; each request once
INFO_CATS = ["api_error", "compaction"]                                                              # gross only: the next request after an error / compaction (upper bound)
GROUP = {"redone": "rework", "rebrief": "rework", "review_later": "rework", "rerun": "rework", "tool_error": "rework", "idle_wake": "waste", "poll": "waste", "wait": "waste"}


def money(x):
    return "$%.0f" % x if abs(x) >= 100 else "$%.2f" % x


def mtok(x):
    return "%.1fM" % (x / 1e6) if x >= 1e5 else "%d" % x


class Acc:
    """Sums of requests, tokens (in, out, cache write, cache read) and cost."""
    __slots__ = ("n", "inp", "out", "cw", "cr", "cost")

    def __init__(self):
        self.n = self.inp = self.out = self.cw = self.cr = 0
        self.cost = 0.0

    def add(self, r):
        self.n += 1
        self.inp += r[0]
        self.out += r[1]
        self.cw += r[2]
        self.cr += r[3]
        self.cost += r[4]

    def d(self):
        return dict(n=self.n, inp=self.inp, out=self.out, cw=self.cw, cr=self.cr, cost=round(self.cost, 4),
                    tokens=self.inp + self.out + self.cw + self.cr)


def win_of(ts):
    """windows a request belongs to."""
    return ("full", "complete") if ts[:19] >= COMPLETE_FROM else ("full",)


def run(a, start_s, end_s, dbp):
    out = a.out
    ql = QLog(os.path.join(out, "queries.md"))
    db = sqlite3.connect(dbp)
    S = {}  # summary json
    S["window"] = dict(start=start_s, end=end_s, complete_from=COMPLETE_FROM)
    S["scan_meta"] = dict(db.execute("select k,v from meta").fetchall())
    th, native, runs, t3_seats = load_t3()

    # ------------------------------------------------------------ files, seats, units
    files = {}
    by_session = collections.defaultdict(list)
    by_agent = {}
    subs_of = collections.defaultdict(list)
    for r in db.execute("select fidx,path,session,is_sub,parent,first_ts,cwd,entrypoint,first_user_hash,first_user_head from files"):
        f = dict(fidx=r[0], path=r[1], session=r[2], is_sub=r[3], parent=r[4], first_ts=r[5] or "", cwd=r[6] or "", entry=r[7], fuh=r[8], head=r[9] or "")
        files[r[0]] = f
        if f["is_sub"]:
            subs_of[f["parent"]].append(r[0])
            m = re.match(r"agent-(.+)\.jsonl$", os.path.basename(f["path"]))
            if m:
                by_agent[m.group(1)] = r[0]
        else:
            by_session[f["session"]].append(r[0])
    main_head = {}
    for sid, fl in by_session.items():
        fl.sort(key=lambda i: files[i]["first_ts"])
        main_head[sid] = files[fl[0]]["head"]
    for f in files.values():
        sid = f["parent"] if f["is_sub"] else f["session"]
        f["unit"] = sid
        tid = native.get(sid)
        t = th.get(tid) if tid else None
        f["thread"] = tid
        f["title"] = t["title"] if t else ""
        f["t3model"] = t["model"] if t else None
        inst = t["instance"] if t else None
        head = main_head.get(sid) or f["head"]
        f["seat"] = seat_label(t3_seats.seat_of(tid, inst) if t else None, inst, head)
        f["seat_how"] = "t3" if t else ("brief" if SEAT_RE_OK(head) else "none")
        if not f["title"]:
            f["title"] = (head or "")[:60].replace("\n", " ")

    # ------------------------------------------------------------ de-duplicated requests
    print("stage 2: building de-duplicated request table", flush=True)
    db.execute("drop table if exists ureqs")
    db.execute("""create table ureqs as select fidx,seq,msgid,ts,model,inp,out,cw5,cw1,cr,cost,adv_cost,turn,ntools,tools from (
        select r.*, row_number() over (partition by r.msgid order by f.first_ts, r.fidx) rn from reqs r join files f on f.fidx=r.fidx) where rn=1""")
    db.execute("create index i_u on ureqs(fidx,seq)")
    db.commit()
    n_raw = db.execute("select count(*) from reqs").fetchone()[0]
    n_u = db.execute("select count(*) from ureqs").fetchone()[0]
    S["requests_raw"], S["requests_dedup"] = n_raw, n_u
    unpriced = json.loads(S["scan_meta"].get("unpriced") or "{}")
    S["unpriced_models"] = unpriced

    # per-file request index for "next request after event"
    seqs = collections.defaultdict(list)
    seqinfo = {}
    for fidx, seq, ts, i, o, c5, c1, cr, cost, adv in db.execute("select fidx,seq,ts,inp,out,cw5,cw1,cr,cost,adv_cost from ureqs order by fidx,seq"):
        seqs[fidx].append(seq)
        seqinfo[(fidx, seq)] = (i, o, c5 + c1, cr, cost + adv, ts)

    # ------------------------------------------------------------ totals (denominator)
    tot = {w: collections.defaultdict(Acc) for w in WINDOWS}
    for (fidx, seq), v in seqinfo.items():
        f = files[fidx]
        for w in win_of(v[5]):
            tot[w][f["seat"]].add(v[:5])
            tot[w]["ALL"].add(v[:5])
            if f["is_sub"]:
                tot[w]["(of which Task-tool subagent files)"].add(v[:5])
    S["totals"] = {w: {k: v.d() for k, v in tot[w].items()} for w in WINDOWS}
    json.dump(S["totals"], open(os.path.join(out, "totals_by_seat.json"), "w"), indent=1)
    ql.add("tot", "Week totals: de-duplicated Claude Code requests (one per message.id, earliest file wins) by seat; seat from the T3 thread of the session, else the 'Seat:' line of the first user message; Task-tool subagent files take their parent's seat",
           "data/totals_by_seat.json", "python3 -I -c \"import json;d=json.load(open('data/totals_by_seat.json'));print(json.dumps(d,indent=1)[:3000])\"; one request per msgid: select * from reqs r where r.rowid=(select r2.rowid from reqs r2 join files f2 on f2.fidx=r2.fidx where r2.msgid=r.msgid order by f2.first_ts,r2.fidx limit 1) (data/scan.sqlite); cost = list rate of the usage on the kept line")
    W = {w: S["totals"][w]["ALL"]["cost"] for w in WINDOWS}
    WT = {w: S["totals"][w]["ALL"]["tokens"] for w in WINDOWS}
    print("TOTAL full: requests=%d tokens=%s cost=%s | complete: requests=%d tokens=%s cost=%s (Claude Code transcripts on this host)" % (
        S["totals"]["full"]["ALL"]["n"], mtok(WT["full"]), money(W["full"]), S["totals"]["complete"]["ALL"]["n"], mtok(WT["complete"]), money(W["complete"])), flush=True)

    # ------------------------------------------------------------ calls: classify, per-request masks, gate calls, failures
    print("stage 2: classifying tool calls", flush=True)
    failed = {}  # tuid -> error text
    err_rows_raw = db.execute("select fidx,seq,ts,kind,status,tool,text,a,b from evs where kind!='queue' order by fidx,seq").fetchall()
    _seen_ev, err_rows = set(), []
    for r in err_rows_raw:   # resumed/forked files copy history: one event per (kind, ts, status, tool, text)
        kk = (r[3], r[2], r[4], r[5], r[6], r[7], r[8])
        if kk in _seen_ev:
            continue
        _seen_ev.add(kk)
        err_rows.append(r)
    S["events_raw_vs_dedup"] = dict(raw=len(err_rows_raw), dedup=len(err_rows))
    for r in err_rows:
        if r[3] == "tool_err":
            tuid, _, txt = (r[6] or "").partition("|")
            failed[tuid] = (r[5], txt)
    mask = {}          # (fidx,seq) -> bit0 other, bit1 poll, bit2 wait
    tool_by_req = {}   # for top lists
    gate_calls = []    # (fidx, seq, ts, unit, gate_text, tuid)
    explicit = []      # explicit reruns
    toolerr_req = {}   # (fidx,seq) -> kind
    changes = collections.defaultdict(list)  # unit -> timestamps of edits/commits/checkouts (code changed)
    cancel_calls, delegate_calls, send_calls, launch_calls, interrupt_calls, pr_close, thread_wait_calls = [], [], [], [], [], [], []
    ncalls = 0
    for fidx, seq, ts, tool, key, h, tuid, nch in db.execute("select c.fidx,c.seq,c.ts,c.tool,c.key,c.hash,c.tuid,c.nchars from calls c join ureqs u on u.fidx=c.fidx and u.seq=c.seq order by c.fidx,c.seq"):
        ncalls += 1
        cls, gate = classify_call(tool, key)
        k = (fidx, seq)
        m = mask.get(k, 0)
        m |= {"other": 1, "poll": 2, "wait": 4}[cls]
        mask[k] = m
        unit = files[fidx]["unit"]
        if gate:
            gate_calls.append((fidx, seq, ts, unit, gate, tuid))
        if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") or (tool == "Bash" and re.search(r"\bgit (commit|checkout|switch|merge|rebase|pull|reset|apply|cherry-pick|stash|am)\b|\bsed -i\b|\bpatch -p", key)):
            changes[unit].append(ts)
        if tool == "Bash":
            ek = explicit_rerun(key)
            if ek:
                explicit.append((fidx, seq, ts, unit, ek + " | " + key[:140]))
            if re.search(r"\bgh pr close\b", key):
                pr_close.append((fidx, seq, ts, unit, key[:160]))
        elif tool.endswith("task_cancel"):
            cancel_calls.append((fidx, seq, ts, unit, key))
        elif tool.endswith("delegate_task"):
            delegate_calls.append((fidx, seq, ts, unit, key, h, tuid))
        elif tool.endswith("t3_thread_launch"):
            launch_calls.append((fidx, seq, ts, unit, key, h, tuid))
        elif tool.endswith("t3_thread_send"):
            send_calls.append((fidx, seq, ts, unit, key, h, tuid))
        elif tool.endswith("t3_thread_interrupt"):
            interrupt_calls.append((fidx, seq, ts, unit, key))
        if tuid in failed:
            et, txt = failed[tuid]
            if not txt.startswith("Exit code"):
                toolerr_req[k] = txt[:60]
    for u in changes:
        changes[u].sort()
    S["calls_joined"] = ncalls

    # ------------------------------------------------------------ turns / idle wakes
    turn_src = {}
    for fidx, turn, ts, src, head, h, nch in db.execute("select fidx,turn,ts,src,head,hash,nchars from turns"):
        turn_src[(fidx, turn)] = (src, ts, head, nch)
    tcost = collections.defaultdict(lambda: [0, 0, 0, 0, 0.0, 0, True, 0])  # per (fidx,turn): in,out,cw,cr,cost, nreq, idle(no action), first-req cw
    first_req = {}
    for fidx, seq, turn, ts in db.execute("select fidx,seq,turn,ts from ureqs order by fidx,seq"):
        v = seqinfo[(fidx, seq)]
        t = tcost[(fidx, turn)]
        for i in range(4):
            t[i] += v[i]
        t[4] += v[4]
        t[5] += 1
        if mask.get((fidx, seq), 0) & 1:
            t[6] = False
        if (fidx, turn) not in first_req:
            first_req[(fidx, turn)] = (fidx, seq)
            t[7] = v[2]
    idle_turn = {}
    for k, t in tcost.items():
        ts_ = turn_src.get(k)
        if ts_ and ts_[0] in WAKE_SRC and t[6] and t[1] <= 600 and t[5] >= 1:
            idle_turn[k] = ts_[0]
    S["idle_turns"] = len(idle_turn)
    with open(os.path.join(out, "idle_turns.csv"), "w", newline="") as fh:
        w_ = csv.writer(fh)
        w_.writerow(["path", "turn", "ts", "src", "seat", "requests", "out_tokens", "cost", "wake_head"])
        for (f_, t_), src_ in sorted(idle_turn.items(), key=lambda kv: turn_src[kv[0]][1]):
            tc = tcost[(f_, t_)]
            w_.writerow([files[f_]["path"], t_, turn_src[(f_, t_)][1], src_, files[f_]["seat"], tc[5], tc[1], round(tc[4], 4), turn_src[(f_, t_)][2][:100].replace("\n", " ")])
    # wake statistics by source and seat: all wake turns, and the idle ones (no action, <=600 output tokens)
    wk = {w: collections.defaultdict(lambda: dict(turns=0, cost=0.0, tokens=0, idle_turns=0, idle_cost=0.0, idle_tokens=0, idle_first_ctx=0)) for w in WINDOWS}
    for k, t in tcost.items():
        ts_ = turn_src.get(k)
        if not ts_ or ts_[0] not in WAKE_SRC:
            continue
        seat = files[k[0]]["seat"]
        for w in (("full", "complete") if ts_[1][:19] >= COMPLETE_FROM else ("full",)):
            for key in ("src:" + ts_[0], "ALL", "seat:" + seat):
                d = wk[w][key]
                d["turns"] += 1
                d["cost"] += t[4]
                d["tokens"] += t[0] + t[1] + t[2] + t[3]
                if k in idle_turn:
                    d["idle_turns"] += 1
                    d["idle_cost"] += t[4]
                    d["idle_tokens"] += t[0] + t[1] + t[2] + t[3]
                    fk = first_req.get(k)
                    if fk:
                        v0 = seqinfo[fk]
                        d["idle_first_ctx"] += v0[0] + v0[2] + v0[3]
    S["wakes"] = {w: {k: {kk: (round(vv, 2) if isinstance(vv, float) else vv) for kk, vv in d.items()} for k, d in wk[w].items()} for w in WINDOWS}
    ql.add("wake", "Wake turns: a turn starts at each non-tool-result user record; source from its opening text (run-and-wake notice, task-notification, 'Delegated task' result, Discord event, agent message, scheduled/ask wake). Idle wake = the turn made no tool call other than status checks/waits, wrote <=600 output tokens in total, and has >=1 request. Cost = every request of the turn (full price of the re-read context)",
           "data/summary.json[wakes], data/tables.md", "python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['wakes'],indent=1))\"; per-turn rows: head -3 data/idle_turns.csv")

    # ------------------------------------------------------------ reviews
    print("stage 2: review logs", flush=True)
    rev = analyse_reviews(a, start_s, end_s, files, by_session, subs_of, by_agent, th, t3_seats, native, seqs, seqinfo, ql, S, tot)
    req_review = rev["req_review"]  # (fidx,seq) -> (item, review_round, log_round)

    # ------------------------------------------------------------ session level: redone / rebrief
    print("stage 2: redone work and re-briefs", flush=True)
    sess = analyse_sessions(a, start_s, end_s, db, files, by_session, subs_of, th, t3_seats, native, runs, seqs, seqinfo, cancel_calls, delegate_calls, launch_calls, send_calls,
                            interrupt_calls, pr_close, turn_src, ql, S, failed)

    # ------------------------------------------------------------ reruns
    print("stage 2: reruns", flush=True)
    rr = analyse_reruns(a, files, gate_calls, explicit, failed, turn_src, seqs, seqinfo, changes, ql, S)

    # ------------------------------------------------------------ errors
    print("stage 2: errors", flush=True)
    er = analyse_errors(a, files, err_rows, seqs, seqinfo, toolerr_req, th, runs, turn_src, ql, S, start_s, db)

    # ------------------------------------------------------------ per-request attribution
    print("stage 2: attributing requests", flush=True)
    gross = {c: {w: collections.defaultdict(Acc) for w in WINDOWS} for c in CATS + INFO_CATS + ["review_first"]}
    excl = {c: {w: collections.defaultdict(Acc) for w in WINDOWS} for c in CATS + ["review_first", "none"]}
    top = {c: collections.defaultdict(lambda: [0.0, 0, 0]) for c in CATS + INFO_CATS + ["review_first"]}  # key -> cost, requests, tokens (full window)
    union = {w: collections.defaultdict(Acc) for w in WINDOWS}
    union_nowait = {w: collections.defaultdict(Acc) for w in WINDOWS}
    redone_units, rebrief_files = sess["redone_units"], sess["rebrief_files"]
    err_after, comp_after, rerun_req = er["err_after"], er["comp_after"], rr["rerun_req"]
    for (fidx, seq), v in seqinfo.items():
        f = files[fidx]
        k = (fidx, seq)
        row = v[:5]
        m = mask.get(k, 0)
        flags = []
        if f["unit"] in redone_units:
            flags.append("redone")
        if fidx in rebrief_files:
            flags.append("rebrief")
        rv = req_review.get(k)
        if rv:
            flags.append("review_later" if rv[1] > 1 else "review_first")
        if k in rerun_req:
            flags.append("rerun")
        if k in err_after:
            flags.append("api_error")
        if k in comp_after:
            flags.append("compaction")
        if k in toolerr_req:
            flags.append("tool_error")
        # turn level: idle wake
        outtok = v[1]
        if m and not (m & 1) and outtok <= 400:
            flags.append("wait" if (m & 4) else "poll")
        flags_set = set(flags)
        if (fidx, seq) in idle_req_cache(idle_turn, tcost, first_req, fidx, seq, db):
            flags_set.add("idle_wake")
        cost_row = row
        wins = win_of(v[5])
        for fl in flags_set:
            for w in wins:
                gross[fl][w][f["seat"]].add(cost_row)
                gross[fl][w]["ALL"].add(cost_row)
            tk = {"review_first": rv[0] if rv else "", "review_later": rv[0] if rv else ""}.get(fl, f["unit"])
            tp = top[fl][tk]
            tp[0] += v[4]
            tp[1] += 1
            tp[2] += v[0] + v[1] + v[2] + v[3]
        pick = None
        for c in CATS:
            if c in flags_set:
                pick = c
                break
        for w in wins:
            excl[pick or ("review_first" if "review_first" in flags_set else "none")][w][f["seat"]].add(cost_row)
            excl[pick or ("review_first" if "review_first" in flags_set else "none")][w]["ALL"].add(cost_row)
            if pick:
                union[w][f["seat"]].add(cost_row)
                union[w]["ALL"].add(cost_row)
                if pick != "wait":
                    union_nowait[w][f["seat"]].add(cost_row)
                    union_nowait[w]["ALL"].add(cost_row)
    S["gross"] = {c: {w: {s: x.d() for s, x in gross[c][w].items()} for w in WINDOWS} for c in gross}
    S["exclusive"] = {c: {w: {s: x.d() for s, x in excl[c][w].items()} for w in WINDOWS} for c in excl}
    S["union"] = {w: {s: x.d() for s, x in union[w].items()} for w in WINDOWS}
    S["union_without_waits"] = {w: {s: x.d() for s, x in union_nowait[w].items()} for w in WINDOWS}

    # top lists
    tops = {}
    for c, d in top.items():
        rows = sorted(d.items(), key=lambda kv: -kv[1][0])[:10]
        out_rows = []
        for key, (cost, n, tk) in rows:
            title = ""
            seat = ""
            if key in th or key in native:
                pass
            fl = by_session.get(key)
            if fl:
                seat = files[fl[0]]["seat"]
                title = files[fl[0]]["title"]
            out_rows.append(dict(key=key, seat=seat, title=title[:80], cost=round(cost, 2), requests=n, tokens=tk))
        tops[c] = out_rows
    S["top10"] = tops
    with open(os.path.join(out, "top10_by_category.json"), "w") as fh:
        json.dump(tops, fh, indent=1)
    ql.add("attr", "Per-request attribution. Gross = every request carrying the flag (a request can carry several). Exclusive = one category per request, priority " + " > ".join(CATS),
           "data/summary.json (gross, exclusive, union), data/top10_by_category.json, data/tables.md",
           "python3 -I -c \"import json;s=json.load(open('data/summary.json'));print(json.dumps(s['union']['full']['ALL']));[print(k,json.dumps(v['full']['ALL'])) for k,v in s['exclusive'].items()]\"; flags per request: redone (session in replaced/cancelled set) | rebrief (later session with a duplicate first brief) | review_later/review_first (session joined to a logged review round, review_round>1 or ==1) | rerun (issuing request and the next request of a repeated gate/CI command) | api_error (first request after a 429/5xx/overloaded error or retry) | compaction (first request after a compact_boundary) | tool_error (issuing request of a call whose result is a tool error other than 'Exit code N') | idle_wake (every request of a wake turn that made no non-status tool call and <=600 output tokens) | poll/wait (request whose calls are all status checks / blocking waits, output<=400 tokens)")

    json.dump(S, open(os.path.join(out, "summary.json"), "w"), indent=1, default=str)
    report(out, S, W, WT, rev, sess, rr, er, ql)


SEAT_LINE = re.compile(r"Seat:\s*\**\s*([A-Za-z]+)")


def SEAT_RE_OK(head):
    return bool(head and SEAT_LINE.search(head))


_idle_cache = {}


def idle_req_cache(idle_turn, tcost, first_req, fidx, seq, db):
    """set of (fidx,seq) belonging to idle wake turns: built lazily once."""
    if not _idle_cache:
        s = set()
        want = {}
        for (f, t) in idle_turn:
            want.setdefault(f, set()).add(t)
        for f, ts_ in want.items():
            for seq_, turn in db.execute("select seq,turn from ureqs where fidx=?", (f,)):
                if turn in ts_:
                    s.add((f, seq_))
        _idle_cache["s"] = s
    return _idle_cache["s"] if (fidx, seq) in _idle_cache["s"] else ()


# ================================================================ reviews
def is_reviewer_thread(tid, t, seat_of):
    return seat_of(tid, t.get("instance")) == "reviewer" or bool(re.search(r"review|re-?check", t.get("title", "").lower()))


def analyse_reviews(a, start_s, end_s, files, by_session, subs_of, by_agent, th, t3_seats, native, seqs, seqinfo, ql, S, tot):
    out = a.out
    items = {}
    for d in sorted(glob.glob(os.path.join(REVIEW_ROOT, "*"))):
        item = os.path.basename(d)
        fp = os.path.join(d, "findings.jsonl")
        if not os.path.exists(fp):
            continue
        it = dict(item=item, rounds=[], findings={}, label={}, judge=[], redesign=[], escape=[], disp={})
        for line in open(fp, errors="replace"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ev = e.get("event")
            if ev == "round":
                it["rounds"].append(e)
            elif ev == "finding":
                it["findings"][e["id"]] = e
            elif ev == "label":
                it["label"][e["id"]] = e
            elif ev == "judge":
                it["judge"].append(e)
            elif ev == "redesign":
                it["redesign"].append(e)
            elif ev == "escape":
                it["escape"].append(e)
            elif ev == "disposition":
                it["disp"][e["id"]] = e
        items[item] = it
    inwin = lambda at: start_s <= (at or "")[:19] <= end_s
    # join each in-window round to transcript files
    rejected_join = [0]
    forms = collections.Counter()
    formsj = collections.Counter()
    rounds = []
    for item, it in items.items():
        for r in it["rounds"]:
            if not inwin(r.get("at")):
                continue
            s = str(r.get("session") or "")
            fl = []
            if s.startswith("thread:") or s.startswith("mcp:"):
                form = "t3-thread-id"
                t_ = th.get(s) or {}
                if is_reviewer_thread(s, t_, t3_seats.seat_of):
                    for nid in t_.get("natives", []):
                        fl += by_session.get(nid, [])
                        for sf in subs_of.get(nid, []):
                            fl.append(sf)
                else:
                    rejected_join[0] += 1
            elif re.fullmatch(r"a[0-9a-f]{16}", s):
                form = "agent-id(17 hex)"
                if s in by_agent:
                    fl.append(by_agent[s])
            elif re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s):
                form = "session-uuid"
                cand_ = by_session.get(s, [])
                if cand_ and all(files[i]["seat"] == "reviewer" or re.search(r"Reviewer|review sub-agent", files[i]["head"][:400]) for i in cand_):
                    fl += cand_
                    fl += subs_of.get(s, [])
                elif cand_:
                    rejected_join[0] += 1
            elif re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s):
                form = "uuid-embedded"
                u = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s).group(0)
                fl += by_session.get(u, []) + subs_of.get(u, [])
            else:
                form = "label/other"
            forms[form] += 1
            fl = sorted(set(fl))
            if fl:
                formsj[form] += 1
            rounds.append(dict(item=item, round=r.get("round"), rr=r.get("review_round") or 1, stage=r.get("stage"), verdict=r.get("verdict"), at=r.get("at"),
                               session=s, model=r.get("model"), log_cost=r.get("cost_usd"), files=fl, form=form))
    # attribute requests to rounds (rounds that share a session split by their log time)
    by_file_rounds = collections.defaultdict(list)
    for i, r in enumerate(rounds):
        for f in r["files"]:
            by_file_rounds[f].append(i)
    req_review = {}
    for r in rounds:
        r["cost"] = {w: 0.0 for w in WINDOWS}
        r["tok"] = {w: 0 for w in WINDOWS}
        r["n"] = 0
    claimed_by_other = collections.Counter()
    for f, idxs in by_file_rounds.items():
        idxs.sort(key=lambda i: rounds[i]["at"])
        ats = [rounds[i]["at"][:19] for i in idxs]
        for seq in seqs.get(f, []):
            v = seqinfo[(f, seq)]
            p = bisect.bisect_left(ats, v[5][:19])
            i = idxs[min(p, len(idxs) - 1)]
            r = rounds[i]
            if (f, seq) in req_review:
                continue
            req_review[(f, seq)] = (r["item"], r["rr"], r["round"])
            r["n"] += 1
            for w in (("full", "complete") if v[5][:19] >= COMPLETE_FROM else ("full",)):
                r["cost"][w] += v[4]
                r["tok"][w] += v[0] + v[1] + v[2] + v[3]
    # cost per round: transcript join where there is one, else the log's own cost_usd (no extrapolation for the rest)
    for r in rounds:
        if r["files"]:
            r["src"] = "transcript"
            r["ce"] = dict(r["cost"])
        elif r["log_cost"] not in (None, ""):
            r["src"] = "log"
            r["ce"] = {w: (float(r["log_cost"]) if (w == "full" or r["at"][:19] >= COMPLETE_FROM) else 0.0) for w in WINDOWS}
            r["tok"] = {w: 0 for w in WINDOWS}
        else:
            r["src"] = None
            r["ce"] = {w: 0.0 for w in WINDOWS}
    # per round table
    rows = []
    for r in rounds:
        rows.append([r["item"], r["round"], r["rr"], r["stage"], r["verdict"], r["at"], r["form"], len(r["files"]), r["n"], round(r["ce"]["full"], 3), round(r["ce"]["complete"], 3),
                     r["log_cost"] if r["log_cost"] is not None else ""])
    with open(os.path.join(out, "review_rounds.csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["item", "log_round", "review_round", "stage", "verdict", "at", "session_form", "files", "requests", "cost_full", "cost_complete", "log_cost_usd"])
        w.writerows(rows)
    # cross-check with the log's own cost_usd
    both = [(r["cost"]["full"], float(r["log_cost"])) for r in rounds if r["files"] and r["log_cost"] not in (None, "")]
    xs = sum(x for x, y in both)
    ys = sum(y for x, y in both)
    S["review_join"] = dict(joins_rejected_not_a_reviewer_session=rejected_join[0], rounds_costed_by_log_only=sum(1 for r in rounds if r["src"] == "log"), rounds_without_cost=sum(1 for r in rounds if r["src"] is None), rounds_in_window=len(rounds), forms=dict(forms), joined_by_form=dict(formsj), joined=sum(formsj.values()),
                            crosscheck_rounds=len(both), crosscheck_ours=round(xs, 2), crosscheck_log=round(ys, 2))
    # per item
    irows = []
    agg = {w: dict(total=0.0, later=0.0, first=0.0, tok_total=0, tok_later=0, rounds=0, later_rounds=0, fail=0, joined_rounds=0, later_joined=0) for w in WINDOWS}
    per_item = {}
    for item, it in items.items():
        rin = [r for r in rounds if r["item"] == item]
        if not rin:
            continue
        allr = it["rounds"]
        fails = sum(1 for r in rin if r["verdict"] == "fail")
        blk = [f for f in it["findings"].values() if f.get("effective") == "blocking" and inwin(f.get("at"))]
        rep = 0
        for f in blk:
            lb = it["label"].get(f["id"])
            if lb and lb.get("relation") in ("repeat", "follow-on"):
                rep += 1
        churn = sum(1 for j in it["judge"] if j.get("verdict") == "churning" and inwin(j.get("at")))
        cost_full = sum(r["ce"]["full"] for r in rin)
        later = sum(r["ce"]["full"] for r in rin if r["rr"] > 1)
        later_log = sum(r["ce"]["full"] for r in rin if r["round"] and r["round"] > 1)
        per_item[item] = dict(item=item, rounds_in_window=len(rin), rounds_all_time=len(allr), max_review_round=max(r["rr"] for r in rin), fail_rounds=fails,
                              blocking=len(blk), repeat_or_followon=rep, churning_verdicts=churn, redesigns=len([x for x in it["redesign"] if inwin(x.get("at"))]),
                              escapes=len(it["escape"]), cost_full=round(cost_full, 3), cost_later_rounds=round(later, 3), cost_after_first_log_round=round(later_log, 3),
                              costed_rounds=sum(1 for r in rin if r["src"]), joined_rounds=sum(1 for r in rin if r["files"]), stages=sorted({r["stage"] for r in rin}))
        irows.append(per_item[item])
    for r in rounds:
        for w in WINDOWS:
            g = agg[w]
            if w == "complete" and r["at"][:19] < COMPLETE_FROM:
                continue
            g["rounds"] += 1
            g["fail"] += r["verdict"] == "fail"
            g["later_rounds"] += r["rr"] > 1
            if r["src"]:
                g["joined_rounds"] += 1
                g["total"] += r["ce"][w]
                g["tok_total"] += r["tok"][w]
                if r["rr"] > 1:
                    g["later"] += r["ce"][w]
                    g["tok_later"] += r["tok"][w]
                    g["later_joined"] += 1
                else:
                    g["first"] += r["ce"][w]
    S["review"] = agg
    json.dump(irows, open(os.path.join(out, "review_items.json"), "w"), indent=1)
    rvw = {w: collections.Counter() for w in WINDOWS}
    for item, it in items.items():
        for w in WINDOWS:
            ok = lambda at: inwin(at) and (w == "full" or (at or "")[:19] >= COMPLETE_FROM)
            nr = [r for r in it["rounds"] if ok(r.get("at"))]
            if not nr:
                continue
            rvw[w]["items"] += 1
            rvw[w]["rounds"] += len(nr)
            rvw[w]["rounds_review_round_gt1"] += sum(1 for r in nr if (r.get("review_round") or 1) > 1)
            rvw[w]["FAIL_rounds"] += sum(1 for r in nr if r.get("verdict") == "fail")
            rvw[w]["items_with_FAIL"] += any(r.get("verdict") == "fail" for r in nr)
            rvw[w]["items_with_2plus_rounds"] += len(nr) >= 2
            for f in it["findings"].values():
                if f.get("effective") == "blocking" and ok(f.get("at")):
                    rvw[w]["blocking_findings"] += 1
                    lb = it["label"].get(f["id"])
                    if lb:
                        rvw[w]["blocking_labelled"] += 1
                        if lb.get("relation") in ("repeat", "follow-on"):
                            rvw[w]["blocking_repeat_or_followon"] += 1
            rvw[w]["churning_verdicts"] += sum(1 for j in it["judge"] if j.get("verdict") == "churning" and ok(j.get("at")))
            rvw[w]["judge_verdicts"] += sum(1 for j in it["judge"] if ok(j.get("at")))
            rvw[w]["redesign_records"] += sum(1 for x in it["redesign"] if ok(x.get("at")))
            rvw[w]["escapes_logged"] += sum(1 for x in it["escape"] if ok(x.get("at")))
            rvw[w]["rounds_with_cost"] += sum(1 for r in rounds if r["item"] == item and r["src"] and ok(r["at"]))
            rvw[w]["later_rounds_with_cost"] += sum(1 for r in rounds if r["item"] == item and r["src"] and r["rr"] > 1 and ok(r["at"]))
    S["review_by_window"] = {w: dict(c) for w, c in rvw.items()}
    hist = collections.Counter()
    for p in per_item.values():
        hist[min(p["max_review_round"], 5)] += 1
    S["review_items"] = dict(items_in_window=len(per_item), rounds_hist_by_max_review_round=dict(sorted(hist.items())),
                             total_blocking=sum(p["blocking"] for p in per_item.values()), repeat_or_followon=sum(p["repeat_or_followon"] for p in per_item.values()),
                             churning=sum(p["churning_verdicts"] for p in per_item.values()), fail_rounds=sum(p["fail_rounds"] for p in per_item.values()),
                             redesigns=sum(p["redesigns"] for p in per_item.values()))
    S["review_top10_cost_later"] = sorted(irows, key=lambda p: -p["cost_later_rounds"])[:10]
    S["review_top10_rounds"] = sorted(irows, key=lambda p: (-p["rounds_in_window"], -p["cost_full"]))[:10]
    ql.add("rev", "Review rounds in window from findings.jsonl 'round' events (at in window), joined to transcripts by the round's session (T3 thread id / agent id / session uuid); requests of a session shared by several rounds are split by the rounds' log times; later rounds = review_round>1 as logged",
           "data/review_rounds.csv, data/review_items.json, data/summary.json[review]", "python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['review'],indent=1))\"; rounds: head -3 data/review_rounds.csv; per-window: python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['review_by_window'],indent=1))\"")
    return dict(req_review=req_review, per_item=per_item, rounds=rounds, agg=agg)


# ================================================================ session-level: redone, re-briefs, cancels
STOP_TITLE = {"builder", "haiku", "sonnet", "opus", "round", "fix", "retry", "redo", "again", "takeover", "resume", "linux", "the", "a", "and", "to", "of", "on", "for", "in", "with", "r1", "r2", "r3", "s", "task"}


SIGNAL = re.compile(r"\b(retry|takeover|take over|redo|again|resume|replacement|rerun|re-run|second attempt|fix-forward)\b")


def title_tokens(t):
    t = re.sub(r"\((builder|haiku|sonnet|opus|linux|[^)]*(builder|haiku|sonnet)[^)]*)\)", " ", t.lower())
    return {w for w in re.findall(r"[a-z0-9]+", t) if w not in STOP_TITLE and len(w) > 1}


def may_be_replaced(t, seat_of, start_s):
    """A thread another agent started in the window that a later thread can redo. A second review is not redone work. The seat is read last: it is the slow part."""
    return (t["created"] >= start_s and t["id"].startswith(("thread:delegated-task", "mcp:launch")) and not re.search(r"review", t["title"].lower())
            and seat_of(t["id"], t["instance"]) != "reviewer")


def builder_runs_not_completed(th, runs, seat_of, start_s, end_s):
    """{(window, status): runs of builder threads that failed or were cancelled or interrupted}. seat_of takes a thread id and the instance that thread runs on."""
    counts = collections.Counter()
    for tid, rl in runs.items():
        bad = [(req, st) for req, _, st, _ in rl if start_s <= (req or "")[:19] <= end_s and st in ("failed", "cancelled", "interrupted")]
        if bad and seat_of(tid, (th.get(tid) or {}).get("instance")) == "builder":
            for req, st in bad:
                counts[("full", st)] += 1
                if req[:19] >= COMPLETE_FROM:
                    counts[("complete", st)] += 1
    return counts


def analyse_sessions(a, start_s, end_s, db, files, by_session, subs_of, th, t3_seats, native, runs, seqs, seqinfo, cancel_calls, delegate_calls, launch_calls, send_calls, interrupt_calls,
                     pr_close, turn_src, ql, S, failed):
    out = a.out
    unit_cost = collections.defaultdict(lambda: {w: 0.0 for w in WINDOWS})
    unit_tok = collections.defaultdict(int)
    for (fidx, seq), v in seqinfo.items():
        u = files[fidx]["unit"]
        for w in (("full", "complete") if v[5][:19] >= COMPLETE_FROM else ("full",)):
            unit_cost[u][w] += v[4]
        unit_tok[u] += v[0] + v[1] + v[2] + v[3]
    def thread_units(t):
        return [n for n in t["natives"] if n in by_session]
    # ---- T3 sibling chains
    cand = [t for t in th.values() if may_be_replaced(t, t3_seats.seat_of, start_s)]
    groups = collections.defaultdict(list)
    for t in cand:
        groups[t["parent"]].append(t)
    chains = []
    loose_same = 0  # same title shape but no cancel/failure/retry signal: not counted
    loose_units = set()
    replaced = []  # earlier attempts
    for parent, ts in groups.items():
        ts.sort(key=lambda t: t["created"])
        used = set()
        for i, t in enumerate(ts):
            if i in used:
                continue
            chain = [t]
            tk = title_tokens(t["title"])
            if len(tk) < 2:
                continue
            for j in range(i + 1, len(ts)):
                if j in used:
                    continue
                u = ts[j]
                tk2 = title_tokens(u["title"])
                if not tk2:
                    continue
                jac = len(tk & tk2) / len(tk | tk2)
                if jac >= 0.85:
                    last = max(runs.get(chain[-1]["id"]) or [("", "", "completed", "")], key=lambda r: r[0] or "")[2]
                    sig = last in ("cancelled", "failed", "interrupted") or bool(SIGNAL.search(u["title"].lower()))
                    if sig:
                        chain.append(u)
                        used.add(j)
                        tk = tk | tk2
                    else:
                        loose_same += 1
                        loose_units.update(thread_units(chain[-1]))
            if len(chain) > 1:
                chains.append(chain)
                replaced.extend(chain[:-1])
    rows = []
    redone_units = set()
    esc = 0
    for chain in chains:
        models = [(c["model"] or "") for c in chain]
        escal = any("haiku" in m for m in models[:-1]) and "sonnet" in models[-1]
        for c in chain[:-1]:
            for u in thread_units(c):
                redone_units.add(u)
        cost = {w: sum(unit_cost[u][w] for c in chain[:-1] for u in thread_units(c)) for w in WINDOWS}
        esc += escal
        rows.append(dict(titles=[c["title"][:70] for c in chain], models=models, attempts=len(chain), escalated_haiku_to_sonnet=escal,
                         cost_earlier_attempts_full=round(cost["full"], 2), cost_earlier_attempts_complete=round(cost["complete"], 2)))
    json.dump(sorted(rows, key=lambda r: -r["cost_earlier_attempts_full"]), open(os.path.join(out, "replaced_chains.json"), "w"), indent=1)
    # ---- task_cancel then relaunch
    cancels = []
    cancel_nonthread = [0]
    spawn_times = collections.defaultdict(list)
    for fidx, seq, ts, unit, key, h, _tu in delegate_calls + launch_calls:
        spawn_times[unit].append(ts)
    for fidx, seq, ts, unit, key in cancel_calls:
        m = re.search(r'"taskId":\s*"([^"]+)"', key)
        tid = None
        cost = {w: 0.0 for w in WINDOWS}
        if m:
            tid = m.group(1)
            tid = "thread:" + tid[5:] if tid.startswith("node:") else tid
            t = th.get(tid)
            if t:
                for u in thread_units(t):
                    for w in WINDOWS:
                        cost[w] += unit_cost[u][w]
        if not (tid and th.get(tid)):
            cancel_nonthread[0] += 1   # a shell/monitor background task id, not a delegated thread
            continue
        relaunch = any(x > ts and _within(ts, x, 3600) for x in spawn_times.get(unit, []))
        cancels.append(dict(ts=ts, unit=unit, thread=tid, seat=files[fidx]["seat"], relaunch_within_1h=relaunch, cost_full=round(cost["full"], 2), cost_complete=round(cost["complete"], 2)))
    cancel_cost = {w: sum(c["cost_" + w] for c in cancels) for w in WINDOWS}
    cancels_w = {w: sum(1 for c in cancels if w == "full" or c["ts"][:19] >= COMPLETE_FROM) for w in WINDOWS}
    relaunch_w = {w: sum(1 for c in cancels if c["relaunch_within_1h"] and (w == "full" or c["ts"][:19] >= COMPLETE_FROM)) for w in WINDOWS}
    # model changes inside one T3 thread (e.g. a builder that began on Haiku and was moved to Sonnet), by run model
    esc_threads = []
    for t_ in th.values():
        rm = sorted(t_.get("run_models") or [])
        if t_["created"] < start_s:
            continue
        seq_models = [m for _, m in rm if m]
        fam = [("haiku" if "haiku" in m else "sonnet" if "sonnet" in m else "opus" if "opus" in m else "other") for m in seq_models]
        for i in range(1, len(fam)):
            if fam[i - 1] == "haiku" and fam[i] == "sonnet":
                esc_threads.append(t_["title"][:70])
                break
    # builder runs that failed or were interrupted/cancelled (T3 status), counted in window
    bad_builder = builder_runs_not_completed(th, runs, t3_seats.seat_of, start_s, end_s)
    json.dump(cancels, open(os.path.join(out, "task_cancels.json"), "w"), indent=1)
    # cancelled threads that also relaunched count as redone
    cancelled_units = set()
    for c in cancels:
        t = th.get(c["thread"])
        if t and c["relaunch_within_1h"]:
            for u in thread_units(t):
                cancelled_units.add(u)
    redone_units |= cancelled_units
    # ---- T3 runs by status
    run_stat = collections.defaultdict(collections.Counter)
    for tid, rl in runs.items():
        inst = (th.get(tid) or {}).get("instance") or "?"
        for req, comp, st, ri in rl:
            if start_s <= (req or "")[:19] <= end_s:
                run_stat[inst][st] += 1
    # ---- re-briefs: same first user message across sessions
    groups = collections.defaultdict(list)
    for f in files.values():
        if f["is_sub"] or not f["fuh"]:
            continue
        groups[f["fuh"]].append(f)
    rebrief_files = set()
    rb_rows = []
    for h, fl in groups.items():
        sess_ids = {f["session"] for f in fl}
        if len(sess_ids) < 2:
            continue
        fl.sort(key=lambda f: f["first_ts"])
        first = fl[0]
        head = first["head"]
        if not (head.startswith(("Act as", "Seat")) or "Seat:" in head[:300]):
            continue  # not a brief: slash commands, start-up prompts, smoke tests
        templated = head.startswith(TEMPLATED_HEADS) or len(sess_ids) >= 25 or "/eval" in first["cwd"]
        later = []
        for f in fl[1:]:
            if f["session"] == first["session"]:
                continue
            shared = db.execute("select count(*) from reqs a join reqs b on a.msgid=b.msgid where a.fidx=? and b.fidx in (%s)" % ",".join(str(x["fidx"]) for x in fl if x is not f and x["first_ts"] <= f["first_ts"]), (f["fidx"],)).fetchone()[0]
            if shared:
                continue  # resume or fork: same conversation
            later.append(f)
        if not later:
            continue
        cost = {w: sum(unit_cost[f["session"]][w] for f in later) for w in WINDOWS}
        rb_rows.append(dict(hash=h, head=head[:100].replace("\n", " "), sessions=len(sess_ids), later_sessions=len(later), later_sessions_complete=sum(1 for f in later if f["first_ts"][:19] >= COMPLETE_FROM), templated=templated, seat=first["seat"],
                            cost_later_full=round(cost["full"], 2), cost_later_complete=round(cost["complete"], 2)))
        if not templated:
            for f in later:
                for i in by_session[f["session"]]:
                    rebrief_files.add(i)
                for i in subs_of.get(f["session"], []):
                    rebrief_files.add(i)
    rb_rows.sort(key=lambda r: -r["cost_later_full"])
    json.dump(rb_rows, open(os.path.join(out, "rebrief_groups.json"), "w"), indent=1)
    # ---- re-sent messages (same text hash to the same thread / a delegate or launch with the same first-2KB-longest-string hash), per window
    resent = collections.Counter()
    seen = {}
    allc = sorted(send_calls + delegate_calls + launch_calls, key=lambda c: c[2])
    for fidx, seq, ts, unit, key, h, tuid in allc:
        if not h:
            continue
        m = re.search(r'"threadId":\s*"([^"]+)"', key)
        kk = (h, m.group(1) if m else "new")
        kind = "send" if m else "brief"
        if kk in seen:
            after_err = seen[kk] in failed
            for w in (("full", "complete") if ts[:19] >= COMPLETE_FROM else ("full",)):
                resent[(w, kind, "retry after a failed call" if after_err else "re-sent after success")] += 1
        seen[kk] = tuid
    steer = collections.Counter()
    modes = collections.Counter()
    for fidx, seq, ts, unit, key, h, _tu in send_calls:
        for w in (("full", "complete") if ts[:19] >= COMPLETE_FROM else ("full",)):
            mm = re.search(r'"mode":\s*"(\w+)"', key)
            modes[(w, mm.group(1) if mm else "none")] += 1
            if re.search(r'"freshContext":\s*true', key):
                steer[(w, "freshContext")] += 1
    qev = collections.Counter()
    for k, n in db.execute("select tool,count(*) from evs where kind='queue' group by 1"):
        qev[k] = n
    S["sessions"] = dict(cancels_by_window=cancels_w, cancels_relaunch_by_window=relaunch_w, cancels_not_a_thread_dropped=cancel_nonthread[0], thread_model_switches_haiku_to_sonnet=len(esc_threads),
                         thread_model_switch_titles=esc_threads[:10], builder_runs_not_completed={"%s/%s" % k: v for k, v in bad_builder.items()}, similar_title_pairs_without_signal=loose_same, similar_title_upper_bound_cost={w: round(sum(unit_cost[u][w] for u in loose_units), 2) for w in WINDOWS}, chains=len(chains), replaced_threads=len(replaced), escalations_haiku_to_sonnet=esc,
                         redone_units=len(redone_units), cancels=len(cancels), cancels_with_relaunch=sum(c["relaunch_within_1h"] for c in cancels), cancelled_cost=cancel_cost,
                         rebrief_groups=len(rb_rows), rebrief_groups_nontemplated=sum(1 for r in rb_rows if not r["templated"]),
                         rebrief_sessions_nontemplated=sum(r["later_sessions"] for r in rb_rows if not r["templated"]), rebrief_sessions_nontemplated_complete=sum(r["later_sessions_complete"] for r in rb_rows if not r["templated"]),
                         rebrief_cost_nontemplated={w: round(sum(r["cost_later_" + w] for r in rb_rows if not r["templated"]), 2) for w in WINDOWS},
                         templated_cost={w: round(sum(r["cost_later_" + w] for r in rb_rows if r["templated"]), 2) for w in WINDOWS},
                         resent={"%s/%s/%s" % k: v for k, v in resent.items()}, send_modes={"%s/%s" % k: v for k, v in modes.items()}, freshContext_sends={k[0]: v for k, v in steer.items()}, interrupts=len(interrupt_calls), queue_events=dict(qev), pr_close_calls=len(pr_close),
                         run_status={k: dict(v) for k, v in run_stat.items()},
                         redone_cost={w: round(sum(unit_cost[u][w] for u in redone_units), 2) for w in WINDOWS},
                         top_chains=sorted(rows, key=lambda r: -r["cost_earlier_attempts_full"])[:10], top_rebrief=rb_rows[:10])
    ql.add("redo", "Redone work: T3 sibling threads under one parent with title-token Jaccard >=0.85 AND (the earlier thread's last run was cancelled/failed/interrupted OR the later title says retry/takeover/redo/again/resume) (reviewers excluded; the last of a chain is the kept one, earlier attempts are redone); task_cancel followed by a delegate/launch in the same session within 1 h; Haiku->Sonnet escalation = earlier attempt haiku and last sonnet; closed-unmerged PRs only as 'gh pr close' commands (T3 PR table is empty and gh is not called)",
           "data/replaced_chains.json, data/task_cancels.json, data/summary.json[sessions]", "python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['sessions'],indent=1))\"; chains: cat data/replaced_chains.json; cancels: cat data/task_cancels.json")
    ql.add("rebrief", "Re-briefs: main sessions whose first user message (first 2 KB, sha1) equals an earlier session's; sessions sharing any message id with the earlier file are resumes/forks and are dropped; only first messages that are briefs (start 'Act as' or 'Seat', or hold a 'Seat:' line) count; groups with >=25 sessions, eval cwd or an automation heading are 'templated' and not counted",
           "data/rebrief_groups.json, data/summary.json[sessions]", "python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['sessions'],indent=1))\"; groups: cat data/rebrief_groups.json")
    return dict(redone_units=redone_units, rebrief_files=rebrief_files, chains=rows, rb=rb_rows, cancels=cancels)


def _within(t1, t2, sec):
    import datetime as dt
    a = dt.datetime.fromisoformat(t1.replace("Z", "+00:00"))
    b = dt.datetime.fromisoformat(t2.replace("Z", "+00:00"))
    return 0 <= (b - a).total_seconds() <= sec


# ================================================================ reruns
def wins(ts):
    return ("full", "complete") if (ts or "")[:19] >= COMPLETE_FROM else ("full",)


def analyse_reruns(a, files, gate_calls, explicit, failed, turn_src, seqs, seqinfo, changes, ql, S):
    out = a.out
    by_unit = collections.defaultdict(list)
    for g in gate_calls:
        by_unit[g[3]].append(g)
    cnt = collections.Counter()   # (window, name)
    rerun_req = {}
    rows = []
    for fidx, seq, ts, unit, gate, tuid in gate_calls:
        for w in wins(ts):
            cnt[(w, "gate_calls")] += 1
    for unit, gl in by_unit.items():
        gl.sort(key=lambda g: g[2])
        seen = {}  # normalised command -> (ts, tuid, strict text)
        ch = changes.get(unit, [])
        for fidx, seq, ts, u, text, tuid in gl:
            kl = norm_gate(text)
            prev = seen.get(kl)
            if prev:
                i0 = bisect.bisect_right(ch, prev[0])
                changed = i0 < len(ch) and ch[i0] < ts
                if changed:
                    for w in wins(ts):
                        cnt[(w, "regate_after_change")] += 1   # code changed between the two runs: ordinary iteration, not rework
                else:
                    same = strict_gate(text) == prev[2]
                    pf = prev[1] in failed
                    kind = "same-text" if same else "same-shape"
                    for w in wins(ts):
                        cnt[(w, "repeat_" + kind)] += 1
                        cnt[(w, "repeat_after_error_result")] += pf
                    rerun_req[(fidx, seq)] = kind
                    nxt = nextseq(seqs, fidx, seq)
                    if nxt:
                        rerun_req[(fidx, nxt)] = kind
                    rows.append((unit, ts, kind, pf, text[:100]))
            seen[kl] = (ts, tuid, strict_gate(text))
    for fidx, seq, ts, unit, text in explicit:
        k = (fidx, seq)
        ek = text.split(" | ", 1)[0]
        for w in wins(ts):
            cnt[(w, "explicit_" + ek.replace(" ", "_"))] += 1
        rerun_req[k] = rerun_req.get(k, "explicit")
        nxt = nextseq(seqs, fidx, seq)
        if nxt:
            rerun_req.setdefault((fidx, nxt), "explicit")
        rows.append((unit, ts, "explicit", False, text[:100]))
    # finished background jobs from run-and-wake notices (deduped on time + text)
    jobs = collections.Counter()
    seen_j = set()
    for (fidx, turn), (src, ts, head, nch) in sorted(turn_src.items(), key=lambda kv: kv[1][1]):
        if src == "run-and-wake" and "job finished" in head:
            if (ts, head) in seen_j:
                continue
            seen_j.add((ts, head))
            m = re.search(r"exit (\d+)", head)
            seat = files[fidx]["seat"]
            key = "kgate" if "kgate" in head else "other-job"
            for w in wins(ts):
                jobs[(w, seat, key, "total")] += 1
                if m and m.group(1) != "0":
                    jobs[(w, seat, key, "nonzero-exit")] += 1
    with open(os.path.join(out, "reruns.csv"), "w", newline="") as fh:
        w_ = csv.writer(fh)
        w_.writerow(["unit", "ts", "kind", "previous_failed", "command"])
        w_.writerows(rows)
    cost = {"full": 0.0, "complete": 0.0}
    tok = {"full": 0, "complete": 0}
    per_unit = collections.defaultdict(lambda: [0.0, 0])
    for (fidx, seq), kind in rerun_req.items():
        v = seqinfo.get((fidx, seq))
        if not v:
            continue
        for w in wins(v[5]):
            cost[w] += v[4]
            tok[w] += v[0] + v[1] + v[2] + v[3]
        per_unit[files[fidx]["unit"]][0] += v[4]
        per_unit[files[fidx]["unit"]][1] += 1
    S["reruns"] = dict(counts={"%s/%s" % k: v for k, v in sorted(cnt.items())},
                       finished_jobs={"%s/%s/%s/%s" % k: v for k, v in sorted(jobs.items())},
                       turn_cost=cost, turn_tokens=tok, requests_flagged=len(rerun_req), by_kind=dict(collections.Counter(rerun_req.values())),
                       top_units=sorted(([u, round(c, 2), n] for u, (c, n) in per_unit.items()), key=lambda x: -x[1])[:10])
    ql.add("rerun", "Reruns: (a) gate calls = Bash command segments (parsed outside quotes/heredocs) that start with kgate, heavy-gate, a *journey* script, run-and-wake ... kgate; (b) repeat = the same gate command again in the same session with NO edit/write/commit/checkout by that session between the two runs (numbers/hashes masked; same-text if byte-identical) - a run after a change is counted apart as regate_after_change; (c) explicit = a command segment that IS kgate-flake-repeat(.sh) or gh run rerun (cat/grep/git mentions are ignored). Cost of a rerun = the issuing request plus the next request of the same file (an upper bound: the whole turn, not just the repeat). Job exits come from '[run-and-wake ...] job finished: exit N' notices, deduped on time+text",
           "data/reruns.csv, data/summary.json[reruns]", "python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['reruns'],indent=1))\"")
    return dict(rerun_req=rerun_req)


def nextseq(seqs, fidx, seq):
    l = seqs.get(fidx) or []
    i = bisect.bisect_right(l, seq)
    return l[i] if i < len(l) else None


# ================================================================ errors
def analyse_errors(a, files, err_rows, seqs, seqinfo, toolerr_req, th, runs, turn_src, ql, S, start_s, db):
    import rework_scan as _scan
    cnt = collections.Counter()   # (window, name)
    comp = []
    err_after, comp_after = {}, {}
    synth_events = []
    sess_hit = {"full": set(), "complete": set()}
    for fidx, seq, ts, kind, status, tool, text, a_, b_ in err_rows:
        ws = wins(ts)
        if kind == "api_synth":
            t0 = (text or "")
            cls = ("weekly/5-hour usage limit" if "hit your" in t0 and "limit" in t0 else "429 rate limit" if status == 429 else "503/server" if status in (500, 502, 503, 504) else
                   "auth" if status in (401, 403) else "network/DNS" if "EAI_AGAIN" in t0 or "reach the API" in t0 else "other")
            for w in ws:
                cnt[(w, "final_failure_records")] += 1
                cnt[(w, "final_failure:" + cls)] += 1
                sess_hit[w].add(files[fidx]["unit"])
            synth_events.append((fidx, seq, ts))
        elif kind == "api_retry":
            for w in ws:
                cnt[(w, "retry_records")] += 1
                cnt[(w, "retry_status:%s" % status)] += 1
            synth_events.append((fidx, seq, ts))
        elif kind == "tool_err":
            _, _, txt = (text or "").partition("|")
            cat = ("exit-code (a command's own exit status, not a mistake)" if txt.startswith("Exit code") else "hook-refusal" if "hook" in txt[:80].lower() or "PreToolUse" in txt[:60] else
                   "no-such-tool" if "No such tool available" in txt[:120] else "invalid-params" if "Invalid parameters" in txt[:60] else "needs-approval" if "requires approval" in txt[:60] else "other")
            for w in ws:
                cnt[(w, "tool_error:" + cat)] += 1
        elif kind == "compact":
            comp.append((fidx, seq, ts, tool, a_, b_))
            for w in ws:
                cnt[(w, "compactions")] += 1
                cnt[(w, "compactions:" + (tool or "?"))] += 1
                cnt[(w, "compaction_pre_tokens_sum")] += a_ or 0
    for fidx, seq, ts in synth_events:
        n = nextseq(seqs, fidx, seq)
        if n:
            err_after[(fidx, n)] = 1
    for fidx, seq, ts, trig, pretok, posttok in comp:
        n = nextseq(seqs, fidx, seq)
        if n:
            comp_after[(fidx, n)] = 1

    def premium(keys):
        """Cache-rebuild premium of the request that follows an event: what it paid for cache writes beyond what those tokens cost as cache reads."""
        tot_ = collections.defaultdict(float)
        by_f = collections.defaultdict(set)
        for f_, q_ in keys:
            by_f[f_].add(q_)
        for f_, qs in by_f.items():
            for q_, mod, c5, c1, ts_, cost_ in db.execute("select seq,model,cw5,cw1,ts,cost+adv_cost from ureqs where fidx=?", (f_,)):
                if q_ in qs:
                    p = (_scan.cost_of(mod, 0, 0, c5, c1, 0) or 0) - (_scan.cost_of(mod, 0, 0, 0, 0, c5 + c1) or 0)
                    for w in wins(ts_):
                        tot_[(w, "n")] += 1
                        tot_[(w, "premium_cost")] += max(0.0, p)
                        tot_[(w, "next_request_cost")] += cost_
                        tot_[(w, "cache_write_tokens")] += c5 + c1
        return {"%s/%s" % k: round(v, 2) for k, v in sorted(tot_.items())}
    synth_by_file = collections.defaultdict(list)
    for fidx, seq, ts in synth_events:
        synth_by_file[fidx].append(seq)
    for fidx, seq, ts, trig, pretok, posttok in comp:
        if any(seq <= s <= seq + 5 for s in synth_by_file.get(fidx, [])):
            for w in wins(ts):
                cnt[(w, "compactions_followed_by_API_error_within_5_requests")] += 1
    failed_runs = collections.Counter()
    for tid, rl in runs.items():
        inst = (th.get(tid) or {}).get("instance") or "?"
        for req, comp_at, st, ri in rl:
            if start_s <= (req or "")[:19] and st in ("failed", "interrupted"):
                for w in wins(req):
                    failed_runs[(w, inst, st)] += 1
    per_day = collections.Counter(ts[:10] for fidx, seq, ts, kind, *_ in err_rows if kind == "api_synth")
    S["errors"] = dict(counts={"%s/%s" % k: v for k, v in sorted(cnt.items())}, sessions_hit={w: len(v) for w, v in sess_hit.items()},
                       final_failures_per_utc_day=dict(sorted(per_day.items())), tool_err_nonexit_requests=len(toolerr_req),
                       cache_premium_after_error=premium(err_after), cache_premium_after_compaction=premium(comp_after),
                       t3_failed_runs={"%s/%s/%s" % k: v for k, v in sorted(failed_runs.items())})
    ql.add("err", "Errors: events deduped on (kind, ts, status, tool, text) because resumed/forked files copy history. final_failure = synthetic assistant record with isApiErrorMessage; retry = system api_error record; tool errors = tool_result is_error classified by its text; compaction = compact_boundary. Cost of an event = the cache-rebuild premium of the NEXT request in the same file (cache-write price minus cache-read price on the tokens it wrote); the whole next-request cost is shown beside it as an upper bound and is not summed into any total",
           "data/summary.json[errors]", "python3 -I -c \"import json;print(json.dumps(json.load(open('data/summary.json'))['errors'],indent=1))\"")
    return dict(err_after=err_after, comp_after=comp_after)


# ================================================================ report
def report(out, S, W, WT, rev, sess, rr, er, ql):
    lines = []

    def tab(title, rowsd):
        lines.append("## " + title)
        for w in WINDOWS:
            lines.append("window=%s total=%s %s" % (w, money(W[w]), mtok(WT[w])))
        lines.append("")

    seats = sorted(k for k in S["totals"]["full"] if k not in ("ALL",) and not k.startswith("("))
    md = ["# Rework tables (generated)\n"]
    for w in WINDOWS:
        md.append("## Totals, window=%s\n\n| seat | requests | tokens | cost | share |\n|---|---|---|---|---|" % w)
        for s in sorted(S["totals"][w], key=lambda k: -S["totals"][w][k]["cost"]):
            d = S["totals"][w][s]
            md.append("| %s | %d | %s | %s | %.1f%% |" % (s, d["n"], mtok(d["tokens"]), money(d["cost"]), 100 * d["cost"] / max(1e-9, W[w])))
        md.append("")
    for kind in ("gross", "exclusive"):
        for w in WINDOWS:
            md.append("## %s by category and seat, window=%s\n\n| category | seat | requests | tokens | cost | %% of week | %% of seat |\n|---|---|---|---|---|---|---|" % (kind, w))
            for c in S[kind]:
                dd = S[kind][c][w]
                for s in sorted(dd, key=lambda k: -dd[k]["cost"]):
                    d = dd[s]
                    sc = S["totals"][w].get(s, {"cost": 0})["cost"] if s != "ALL" else W[w]
                    md.append("| %s | %s | %d | %s | %s | %.2f%% | %.1f%% |" % (c, s, d["n"], mtok(d["tokens"]), money(d["cost"]), 100 * d["cost"] / max(1e-9, W[w]), 100 * d["cost"] / max(1e-9, sc)))
            md.append("")
    for name in ("union", "union_without_waits"):
        for w in WINDOWS:
            md.append("## %s (rework + waste, each request once), window=%s\n\n| seat | requests | tokens | cost | %% of week |\n|---|---|---|---|---|" % (name, w))
            dd = S[name][w]
            for s in sorted(dd, key=lambda k: -dd[k]["cost"]):
                d = dd[s]
                md.append("| %s | %d | %s | %s | %.1f%% |" % (s, d["n"], mtok(d["tokens"]), money(d["cost"]), 100 * d["cost"] / max(1e-9, W[w])))
            md.append("")
    for w in WINDOWS:
        md.append("## Wake turns by source and seat, window=%s (idle = no action, <=600 output tokens)\n\n| key | wake turns | cost | idle turns | idle cost | idle tokens | mean context of an idle wake's first request |\n|---|---|---|---|---|---|---|" % w)
        for k, d in sorted(S["wakes"][w].items(), key=lambda kv: -kv[1]["idle_cost"]):
            md.append("| %s | %d | %s | %d | %s | %s | %s |" % (k, d["turns"], money(d["cost"]), d["idle_turns"], money(d["idle_cost"]), mtok(d["idle_tokens"]), mtok(d["idle_first_ctx"] / max(1, d["idle_turns"]))))
        md.append("")
    md.append("## Top 10 per category (full window; key = session id, or review item for review_*)\n")
    for c, rows_ in S["top10"].items():
        md.append("### %s\n\n| key | seat | cost | requests | tokens | title |\n|---|---|---|---|---|---|" % c)
        for r_ in rows_:
            md.append("| %s | %s | %s | %d | %s | %s |" % (r_["key"][:40], r_["seat"], money(r_["cost"]), r_["requests"], mtok(r_["tokens"]), r_["title"]))
        md.append("")
    md.append("## Review: top 10 items by cost of rounds after the first\n\n| item | rounds | max review round | FAIL | blocking | repeat/follow-on | churning | cost all | cost later |\n|---|---|---|---|---|---|---|---|---|")
    for p in S["review_top10_cost_later"]:
        md.append("| %s | %d | %d | %d | %d | %d | %d | %s | %s |" % (p["item"], p["rounds_in_window"], p["max_review_round"], p["fail_rounds"], p["blocking"], p["repeat_or_followon"], p["churning_verdicts"], money(p["cost_full"]), money(p["cost_later_rounds"])))
    open(os.path.join(out, "tables.md"), "w").write("\n".join(md))

    def g(c, w="full"):
        d = S["gross"][c][w].get("ALL", dict(n=0, tokens=0, cost=0))
        return d
    def e(c, w="full"):
        d = S["exclusive"][c][w].get("ALL", dict(n=0, tokens=0, cost=0))
        return d
    R, RB, SS, RR, EE, WK = S["review"], {w: collections.Counter(c) for w, c in S["review_by_window"].items()}, S["sessions"], S["reruns"]["counts"], S["errors"]["counts"], {w: collections.defaultdict(lambda: collections.defaultdict(float), v) for w, v in S["wakes"].items()}  # a window with no wake turns has no "ALL" row

    def pct(x, w):
        return "%.2f%%" % (100 * x / max(1e-9, W[w]))

    def gc(c, w):
        return S["gross"][c][w].get("ALL", dict(n=0, tokens=0, cost=0))
    print("cat1 repeat_reviews [q:rev]: " + " | ".join(
        "%s: rounds=%d (review_round>1: %d, FAIL %d), blocking=%d (labelled %d, repeat/follow-on %d), churning verdicts %d; review cost %s over %d costed rounds, later rounds %s (%.0f%% of costed review cost, %d costed later rounds) = %s of week" % (
            w, RB[w]["rounds"], RB[w]["rounds_review_round_gt1"], RB[w]["FAIL_rounds"], RB[w]["blocking_findings"], RB[w]["blocking_labelled"], RB[w]["blocking_repeat_or_followon"], RB[w]["churning_verdicts"],
            money(R[w]["total"]), RB[w]["rounds_with_cost"], money(R[w]["later"]), 100 * R[w]["later"] / max(1e-9, R[w]["total"]), RB[w]["later_rounds_with_cost"], pct(R[w]["later"], w)) for w in WINDOWS), flush=True)
    print("cat2 reruns [q:rerun]: " + " | ".join(
        "%s: gate calls=%d, re-gates after a code change=%d (not counted), pure repeats=%d (same-text %d), flake-repeat calls=%d, gh run rerun=%d; turns around reruns %s tokens %s = %s of week" % (
            w, RR.get(w + "/gate_calls", 0), RR.get(w + "/regate_after_change", 0), RR.get(w + "/repeat_same-text", 0) + RR.get(w + "/repeat_same-shape", 0), RR.get(w + "/repeat_same-text", 0),
            RR.get(w + "/explicit_kgate-flake-repeat.sh", 0) + RR.get(w + "/explicit_kgate-flake-repeat", 0), RR.get(w + "/explicit_gh_run_rerun", 0), mtok(gc("rerun", w)["tokens"]), money(gc("rerun", w)["cost"]), pct(gc("rerun", w)["cost"], w)) for w in WINDOWS), flush=True)
    print("cat3 redone_work [q:redo]: " + " | ".join(
        "%s: replaced-thread chains=%d, haiku->sonnet thread switches=%d, task_cancel of delegated threads=%d (%d with a delegate/launch within 1h), builder runs failed/cancelled/interrupted=%s; floor cost %s tokens %s = %s of week; similar-title upper bound adds %s" % (
            w, SS["chains"], SS["thread_model_switches_haiku_to_sonnet"], SS["cancels_by_window"][w], SS["cancels_relaunch_by_window"][w],
            "/".join(str(SS["builder_runs_not_completed"].get("%s/%s" % (w, k), 0)) for k in ("failed", "cancelled", "interrupted")), money(gc("redone", w)["cost"]), mtok(gc("redone", w)["tokens"]), pct(gc("redone", w)["cost"], w),
            money(SS["similar_title_upper_bound_cost"][w])) for w in WINDOWS), flush=True)
    print("cat4 rebriefs [q:rebrief]: " + " | ".join(
        "%s: receiver side: later sessions with an identical brief=%d, cost %s = %s of week; sender side: briefs re-sent %d (after a failed call %d), messages re-sent %d (after a failed call %d); steer sends %d, restart sends %d" % (
            w, SS["rebrief_sessions_nontemplated"] if w == "full" else SS["rebrief_sessions_nontemplated_complete"], money(gc("rebrief", w)["cost"]), pct(gc("rebrief", w)["cost"], w),
            SS["resent"].get(w + "/brief/re-sent after success", 0) + SS["resent"].get(w + "/brief/retry after a failed call", 0), SS["resent"].get(w + "/brief/retry after a failed call", 0),
            SS["resent"].get(w + "/send/re-sent after success", 0) + SS["resent"].get(w + "/send/retry after a failed call", 0), SS["resent"].get(w + "/send/retry after a failed call", 0),
            SS["send_modes"].get(w + "/steer", 0), SS["send_modes"].get(w + "/restart", 0)) for w in WINDOWS), flush=True)
    print("cat5 polling/waiting [q:wake]: " + " | ".join(
        "%s: no-action wake turns=%d cost %s (%s), mean context of such a wake %s; hand-poll requests %d cost %s; blocking-wait requests %d cost %s" % (
            w, WK[w]["ALL"]["idle_turns"], money(WK[w]["ALL"]["idle_cost"]), pct(WK[w]["ALL"]["idle_cost"], w), mtok(WK[w]["ALL"]["idle_first_ctx"] / max(1, WK[w]["ALL"]["idle_turns"])),
            gc("poll", w)["n"], money(gc("poll", w)["cost"]), gc("wait", w)["n"], money(gc("wait", w)["cost"])) for w in WINDOWS), flush=True)
    EP, CP = S["errors"]["cache_premium_after_error"], S["errors"]["cache_premium_after_compaction"]
    print("cat6 errors [q:err]: " + " | ".join(
        "%s: API final failures=%d (429s %d), retries=%d, compactions=%d, tool errors other than exit codes: hook-refusal %d, invalid-params %d, no-such-tool %d, other %d; cache-rebuild premium after errors %s, after compactions %s (next-request cost %s / %s, upper bound, not summed)" % (
            w, EE.get(w + "/final_failure_records", 0), EE.get(w + "/final_failure:429 rate limit", 0), EE.get(w + "/retry_records", 0), EE.get(w + "/compactions", 0),
            EE.get(w + "/tool_error:hook-refusal", 0), EE.get(w + "/tool_error:invalid-params", 0), EE.get(w + "/tool_error:no-such-tool", 0), EE.get(w + "/tool_error:other", 0),
            money(EP.get(w + "/premium_cost", 0)), money(CP.get(w + "/premium_cost", 0)), money(EP.get(w + "/next_request_cost", 0)), money(CP.get(w + "/next_request_cost", 0))) for w in WINDOWS), flush=True)
    print("UNION [q:attr]: " + " | ".join(
        "%s: rework+waste, each request once (redone, rebrief, later reviews, reruns, tool-error requests, no-action wakes, polls, waits) %s = %s of week; without waits %s = %s; week total %s" % (
            w, money(S["union"][w].get("ALL", {}).get("cost", 0)), pct(S["union"][w].get("ALL", {}).get("cost", 0), w), money(S["union_without_waits"][w].get("ALL", {}).get("cost", 0)), pct(S["union_without_waits"][w].get("ALL", {}).get("cost", 0), w), money(W[w])) for w in WINDOWS), flush=True)
