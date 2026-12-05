"""Stage 1: one pass over Claude Code transcripts -> data/scan.sqlite (numbers + short strings only).

Imported by rework_run.py. Read-only on ~/.claude/projects. Stdlib only.

Rules:
- One API request = one assistant message.id. Streaming repeats a message over several lines (each line carries
  one content block); keep the usage of the line with the largest output_tokens and the union of tool_use blocks.
- A turn starts at every user record that is not a tool_result (human, wake, brief, compaction summary, ...).
- Only requests/records with timestamp inside [start, end] are kept.
- Cross-file duplicates (resumed/forked sessions copy history) are resolved later, in SQL (earliest file wins).
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

sys.dont_write_bytecode = True
HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")


# ---------------------------------------------------------------- list rates ($/MTok): copied from advisor_usage.py
def _rate(i, o, cr_mult=0.1, cr=None):
    return (i, o, cr if cr is not None else i * cr_mult, i * 1.25, i * 2.0)


RATES = {
    "claude-opus-5-5": _rate(4, 20, cr=0.20),
    "claude-opus-5": _rate(5, 25),
    "claude-opus-4-8": _rate(5, 25),
    "claude-opus-4-7": _rate(5, 25),
    "claude-opus-4-6": _rate(5, 25),
    "claude-sonnet-5-5": _rate(2, 10, cr=0.20),
    "claude-sonnet-5": _rate(2, 10),
    "claude-sonnet-4-6": _rate(3, 15),
    "claude-fable-5-1": _rate(10, 50, cr=0.25),
    "claude-mythos-5-1": _rate(10, 50, cr=0.25),
    "claude-fable-5": _rate(10, 50),
    "claude-haiku-4-5": _rate(1, 5),
}
ASSUMED = {"claude-fable-5-2": "claude-fable-5-1"}  # no price card: priced as Fable 5.1 (assumption)
HAIKU55_SHORT = _rate(0.10, 0.50)
HAIKU55_LONG = _rate(0.50, 2.50)


def base_model(m):
    if m in RATES or m == "claude-haiku-5-5" or m in ASSUMED:
        return m
    for k in list(RATES) + ["claude-haiku-5-5"] + list(ASSUMED):
        if m.startswith(k + "-20") or m.startswith(k + "["):
            return k
    return m


def cost_of(model, inp, out, cw5, cw1, cr):
    b = base_model(model)
    pt = inp + cw5 + cw1 + cr
    if b == "claude-haiku-5-5":
        r = HAIKU55_LONG if pt > 100_000 else HAIKU55_SHORT
    else:
        r = RATES.get(ASSUMED.get(b, b))
    if r is None:
        return None
    ri, ro, rcr, r5, r1 = r
    return (inp * ri + out * ro + cw5 * r5 + cw1 * r1 + cr * rcr) / 1e6


def usage_tuple(u):
    cc = u.get("cache_creation") or {}
    cw5, cw1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if cw5 is None and cw1 is None:
        cw5, cw1 = u.get("cache_creation_input_tokens") or 0, 0
    return (u.get("input_tokens") or 0, u.get("output_tokens") or 0, cw5 or 0, cw1 or 0, u.get("cache_read_input_tokens") or 0)


# ---------------------------------------------------------------- helpers
def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def h2k(s):
    return hashlib.sha1(s[:2048].encode("utf-8", "replace")).hexdigest()[:16]


def src_of(t):
    """Classify a non-tool-result user record by its opening text."""
    s = t.lstrip()[:200]
    if s.startswith("[run-and-wake"):
        return "run-and-wake"
    if s.startswith("<task-notification"):
        return "task-notification"
    if s.startswith("Delegated task"):
        return "delegated-done"
    if s.startswith("Discord"):
        return "discord"
    if s.startswith("This session is being continued"):
        return "compact-summary"
    if s.startswith("[Request interrupted"):
        return "interrupt"
    if s.startswith("<system-reminder>") or s.startswith("<local-command") or s.startswith("<command-name>"):
        return "system-reminder"
    if s.startswith("Act as ") or s.startswith("Seat:") or s.startswith("Seat "):
        return "brief"
    if s.startswith("From ") or s.startswith("mcp:launch:") or s.startswith("thread:") or s.startswith("Coordinator") or s.startswith("Lead"):
        return "agent-msg"
    if s.startswith("[wake") or s.startswith("[ask #") or s.startswith("[scheduled") or "scheduled task" in s[:80].lower():
        return "scheduled-wake"
    return "other"


SCHEMA = """
create table if not exists files(fidx integer primary key, path text, session text, is_sub integer, parent text, proj text,
  mtime real, first_ts text, last_ts text, cwd text, entrypoint text, first_user_hash text, first_user_head text, nreq integer);
create table if not exists reqs(fidx integer, seq integer, msgid text, ts text, model text, inp integer, out integer, cw5 integer, cw1 integer,
  cr integer, cost real, adv_cost real, turn integer, ntools integer, tools text);
create table if not exists turns(fidx integer, turn integer, ts text, src text, head text, hash text, nchars integer);
create table if not exists calls(fidx integer, seq integer, ts text, tool text, key text, hash text, tuid text, nchars integer);
create table if not exists evs(fidx integer, seq integer, ts text, kind text, status integer, tool text, text text, a integer, b integer);
create table if not exists meta(k text primary key, v text);
"""


def scan_file(path, fidx, rel, start_s, end_s, cur):
    parts = rel.split(os.sep)
    is_sub = "subagents" in parts
    session = parts[1] if is_sub else parts[-1][:-6]
    fm = dict(fidx=fidx, path=rel, session=session, is_sub=int(is_sub), parent=parts[1] if is_sub else None, proj=parts[0],
              mtime=os.path.getmtime(path), first_ts=None, last_ts=None, cwd=None, entrypoint=None, first_user_hash=None,
              first_user_head=None, nreq=0)
    reqs, order = {}, []
    turns, calls, evs = [], [], []
    tool_name = {}
    turn = 0
    n_user = 0
    nreq_seen = 0
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith('{"parentUuid"'):
                if '"attachment":{"type"' in line[:300]:
                    continue
            elif not (line.startswith('{"type":"queue-operation"') or line.startswith('{"type":"assistant"') or line.startswith('{"type":"user"') or line.startswith('{"type":"system"')):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                cur["bad_lines"] = cur.get("bad_lines", 0) + 1
                continue
            ts = d.get("timestamp") or ""
            if fm["first_ts"] is None and ts:
                fm["first_ts"] = ts
            if ts:
                fm["last_ts"] = ts
            if fm["cwd"] is None and d.get("cwd"):
                fm["cwd"], fm["entrypoint"] = d.get("cwd"), d.get("entrypoint")
            inwin = bool(ts) and start_s <= ts[:19] <= end_s
            t = d.get("type")
            if t == "assistant":
                m = d.get("message") or {}
                if not isinstance(m, dict):
                    continue
                if d.get("isApiErrorMessage"):
                    if inwin:
                        txt = text_of(m.get("content"))[:200]
                        evs.append((fidx, nreq_seen, ts, "api_synth", d.get("apiErrorStatus") or 0, d.get("apiErrorType") or d.get("error") or "", txt, 0, 0))
                    continue
                mid = m.get("id")
                model = m.get("model")
                u = m.get("usage")
                if not mid or not u or model == "<synthetic>":
                    continue
                its = u.get("iterations") or []
                main = [usage_tuple(i) for i in its if i.get("type") == "message"] or [usage_tuple(u)]
                adv = [(usage_tuple(i), i.get("model") or "unknown") for i in its if i.get("type") == "advisor_message"]
                o = u.get("output_tokens") or 0
                blocks = []
                ct = m.get("content")
                if isinstance(ct, list):
                    for b in ct:
                        if isinstance(b, dict) and b.get("type") in ("tool_use", "server_tool_use"):
                            blocks.append(b)
                rec = reqs.get(mid)
                if rec is None:
                    nreq_seen += 1
                    rec = dict(seq=nreq_seen, ts=ts, model=model, o=-1, main=None, adv=[], turn=turn, tools={}, inwin=inwin)
                    reqs[mid] = rec
                    order.append(mid)
                if o >= rec["o"]:
                    rec.update(o=o, main=main, adv=adv, ts=ts or rec["ts"], model=model, inwin=bool(ts) and start_s <= (ts or rec["ts"])[:19] <= end_s)
                for b in blocks:
                    rec["tools"].setdefault(b.get("id"), b)
            elif t == "user":
                msg = d.get("message") or {}
                ct = msg.get("content")
                is_res = isinstance(ct, list) and ct and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in ct)
                if is_res:
                    for b in ct:
                        if b.get("is_error") and inwin:
                            tn = tool_name.get(b.get("tool_use_id"), "?")
                            rc = b.get("content")
                            evs.append((fidx, nreq_seen, ts, "tool_err", 0, tn, (b.get("tool_use_id") or "") + "|" + (text_of(rc)[:180] if not isinstance(rc, str) else rc[:180]), 0, 0))
                    continue
                if d.get("isMeta"):
                    continue
                tx = text_of(ct)
                n_user += 1
                turn += 1
                if fm["first_user_hash"] is None and not tx.startswith("<command-name>") and not tx.startswith("<local-command") and not tx.startswith("<system-reminder>"):
                    fm["first_user_hash"], fm["first_user_head"] = h2k(tx), tx[:200]
                if inwin:
                    turns.append((fidx, turn, ts, src_of(tx), tx[:160], h2k(tx), len(tx)))
            elif t == "system":
                st = d.get("subtype")
                if not inwin:
                    continue
                if st == "compact_boundary":
                    cm = d.get("compactMetadata") or {}
                    evs.append((fidx, nreq_seen, ts, "compact", 0, cm.get("trigger") or "", "", cm.get("preTokens") or 0, cm.get("postTokens") or 0))
                elif st == "api_error":
                    er = d.get("error") or {}
                    evs.append((fidx, nreq_seen, ts, "api_retry", er.get("status") or 0, d.get("source") or "", str(er.get("formatted") or er.get("message") or "")[:160],
                                d.get("retryAttempt") or 0, d.get("retryInMs") or 0))
            elif t == "queue-operation":
                if inwin:
                    evs.append((fidx, nreq_seen, ts, "queue", 0, d.get("operation") or "", str(d.get("content") or "")[:120], 0, 0))
    # finalise requests
    for mid in order:
        r = reqs[mid]
        if not r["inwin"] or r["main"] is None:
            continue
        tot = [0, 0, 0, 0, 0]
        cost = 0.0
        for tup in r["main"]:
            for i in range(5):
                tot[i] += tup[i]
            c = cost_of(r["model"], *tup)
            if c is None:
                cur["unpriced"][r["model"]] = cur["unpriced"].get(r["model"], 0) + 1
            else:
                cost += c
        ac = 0.0
        for tup, am in r["adv"]:
            c = cost_of(am, *tup)
            ac += c or 0.0
        names = []
        for tuid, b in r["tools"].items():
            tool_name[tuid] = b.get("name")
            names.append(b.get("name") or "?")
            inp = b.get("input") or {}
            nm = b.get("name") or ""
            if nm == "Bash":
                key = str(inp.get("command") or "")[:400]
                nch = len(str(inp.get("command") or ""))
            elif nm.startswith("mcp__t3-code__"):
                key = json.dumps(inp, ensure_ascii=False)[:700]
                nch = len(json.dumps(inp, ensure_ascii=False))
            elif nm == "Monitor" or nm == "ScheduleWakeup" or nm == "Skill" or nm == "TaskOutput" or nm == "TaskStop":
                key = json.dumps(inp, ensure_ascii=False)[:300]
                nch = len(key)
            else:
                key = ""
                nch = len(json.dumps(inp, ensure_ascii=False)) if inp else 0
            hv = ""
            if nm.startswith("mcp__t3-code__"):
                strs = [v for v in inp.values() if isinstance(v, str)]
                if strs:
                    hv = h2k(max(strs, key=len))
            calls.append((fidx, r["seq"], r["ts"], nm, key, hv, tuid, nch))
        # note: evs/tool_err rows were written with seq at time of reading (number of requests seen)
        cur["rows_reqs"].append((fidx, r["seq"], mid, r["ts"], r["model"], tot[0], tot[1], tot[2], tot[3], tot[4], cost, ac, r["turn"], len(names), "|".join(names)))
        fm["nreq"] += 1
    cur["rows_files"].append(fm)
    cur["rows_turns"].extend(turns)
    cur["rows_calls"].extend(calls)
    cur["rows_evs"].extend(evs)
    return fm


def walk(root):
    for dp, dn, fn in os.walk(root):
        dn.sort()
        for f in sorted(fn):
            if f.endswith(".jsonl"):
                yield os.path.join(dp, f)


def scan_all(start_s, end_s, floor_ts, out_db, limit=None, log=print):
    if os.path.exists(out_db):
        os.remove(out_db)
    db = sqlite3.connect(out_db)
    db.executescript(SCHEMA)
    cur = dict(rows_reqs=[], rows_files=[], rows_turns=[], rows_calls=[], rows_evs=[], unpriced={}, bad_lines=0)
    n = 0
    t0 = time.time()
    skipped = 0
    paths = []
    for p in walk(PROJECTS):
        try:
            if os.path.getmtime(p) < floor_ts:
                skipped += 1
                continue
        except OSError:
            continue
        paths.append(p)
    if limit:
        paths = paths[:limit]
    tot = len(paths)
    for p in paths:
        rel = os.path.relpath(p, PROJECTS)
        try:
            scan_file(p, n, rel, start_s, end_s, cur)
        except OSError:
            continue
        n += 1
        if len(cur["rows_reqs"]) > 20000 or n == tot:
            flush(db, cur)
        if n % 200 == 0:
            log("  scanned %d/%d files, %.0fs" % (n, tot, time.time() - t0))
    flush(db, cur)
    db.execute("insert or replace into meta values('files_scanned',?)", (str(n),))
    db.execute("insert or replace into meta values('files_skipped_mtime',?)", (str(skipped),))
    db.execute("insert or replace into meta values('bad_lines',?)", (str(cur["bad_lines"]),))
    db.execute("insert or replace into meta values('unpriced',?)", (json.dumps(cur["unpriced"]),))
    db.execute("insert or replace into meta values('window',?)", (start_s + "/" + end_s,))
    db.commit()
    db.execute("create index if not exists i_reqs on reqs(fidx,seq)")
    db.execute("create index if not exists i_reqs_m on reqs(msgid)")
    db.execute("create index if not exists i_calls on calls(fidx,seq)")
    db.execute("create index if not exists i_turns on turns(fidx,turn)")
    db.commit()
    db.close()
    return n


def flush(db, cur):
    db.executemany("insert into files values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   [(f["fidx"], f["path"], f["session"], f["is_sub"], f["parent"], f["proj"], f["mtime"], f["first_ts"], f["last_ts"], f["cwd"],
                     f["entrypoint"], f["first_user_hash"], f["first_user_head"], f["nreq"]) for f in cur["rows_files"]])
    db.executemany("insert into reqs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", cur["rows_reqs"])
    db.executemany("insert into turns values(?,?,?,?,?,?,?)", cur["rows_turns"])
    db.executemany("insert into calls values(?,?,?,?,?,?,?,?)", cur["rows_calls"])
    db.executemany("insert into evs values(?,?,?,?,?,?,?,?,?)", cur["rows_evs"])
    db.commit()
    for k in ("rows_reqs", "rows_files", "rows_turns", "rows_calls", "rows_evs"):
        cur[k] = []
