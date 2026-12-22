#!/usr/bin/env python3
"""Where did tokens and cost go: one per-request table for Claude Code + Pi (Claude models), then tables.

Read-only on every source. Stdlib only. One process, no Pool.

    nice -n 10 python3 spend_map.py --start ISO_START --end ISO_END [--out DIR]   (--out defaults to $AUDIT_OUT/spend-map)

Outputs in --out:
  requests.jsonl.gz  one line per API request (Claude Code + Pi Claude models), raw token columns, both seat columns,
                     workstream, kind, session start, cost, advisor cost. Other pieces re-price from this.
  requests.sqlite    the same rows plus units and compactions; every table in tables.md is a SQL query over it.
  tables.md          every table, each headed with its id (q01..), the window, and the SQL that made it.
  queries.md         the id -> SQL / definition / command index the report's tags point to.
  summary.json       machine copy of the main tables.

Sources (opened read-only): ~/.claude/projects/**/*.jsonl (incl. subagents/), ~/.pi/agent/sessions, ~/.codex/sessions,
~/.t3/userdata/statev2.sqlite.

Counting rules are the baseline's: one request = one assistant message id,
largest output_tokens line wins, an id in several files counts once in the file with the earliest first timestamp.
The script scans from the earlier of --start and the baseline window start, so the baseline window is re-run on the same
parser (proof of the parser) and compared with the published figures.
"""
import argparse
import datetime as dt
import glob
import gzip
import json
import math
import os
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lead_rule import INSTANCE_SEAT, Seats  # noqa: E402

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
PI_ROOT = os.path.join(HOME, ".pi", "agent", "sessions")
CODEX_ROOT = os.path.join(HOME, ".codex", "sessions")
T3_DB = os.path.join(HOME, ".t3", "userdata", "statev2.sqlite")
# The owner's first name, as it opens a coordinator prompt ("<name>'s live coordinator"); read at run time, never written down here. Unset: those two rules are skipped.
OWNER = (os.environ.get("AUDIT_OWNER_NAME") or "").strip().lower()
PT = ZoneInfo("America/Los_Angeles")

# ------------------------------------------------------------------ fixed windows and change times
BASE_START, BASE_END = "2026-11-11T18:07:51", "2026-11-13T01:14:00"   # published baseline window (analyze.py output)
CHANGES_FROM = "2026-11-12T00:00:00"                                    # the before/after change tables (q17) compare units from here
COMPLETE_FROM = (os.environ.get("AUDIT_COMPLETE_FROM") or "0000-01-01T00:00:00")[:19]   # the "complete" window starts at max(--start, this); unset, it is the whole window
BASELINE_PUBLISHED = dict(requests=34503, cache_read=6.52e9, cache_write=132.45e6, output=26.10e6, files=784)
# live times (UTC) of the changes the before/after tables compare
CHANGES = [
    ("#370 compaction windows + idle compaction", "2026-11-13T05:45:00"),
    ("#373 seat instances, reader helper, advisor rules", "2026-11-13T07:15:44"),
    ("#530 coordinator seat file trim", "2026-11-13T19:30:45"),
    ("#567 coordinator start-up trim (launchArgs)", "2026-11-13T22:12:00"),
    ("#581/#591 wake gate, shorter events, bulk child reads", "2026-11-14T05:40:54"),
    ("#728 coordinator session start knows its position", "2026-11-16T01:47:25"),
]
NEW_COHORT_START = "2026-11-13T07:15:44"   # sessions that began after #370 and #373 were both live

# ------------------------------------------------------------------ list rates ($/MTok) (input, output, cache read, cw 5m, cw 1h)
# One table for every window. Sonnet 5.5 cache read: $0.10 (analyze.py and the dated research, cut on 2026-10-07).
# The older advisor-usage scripts used $0.20; the total under $0.20 is reported as a sensitivity (cost_s20 column).
# Fable 5.2 has no price card: priced at Fable 5.1, analyze.py used $8/$40.
def _r(i, o, cr, w5=None, w1=None):
    return (i, o, cr, w5 if w5 is not None else i * 1.25, w1 if w1 is not None else i * 2.0)


RATES = {
    "claude-opus-5-5": _r(4, 20, 0.20),
    "claude-opus-5": _r(5, 25, 0.5),
    "claude-opus-4-8": _r(5, 25, 0.5),
    "claude-opus-4-7": _r(5, 25, 0.5),
    "claude-opus-4-6": _r(5, 25, 0.5),
    "claude-sonnet-5-5": _r(2, 10, 0.10),
    "claude-sonnet-5": _r(2, 10, 0.20),
    "claude-sonnet-4-6": _r(3, 15, 0.3),
    "claude-fable-5-1": _r(10, 50, 0.25),
    "claude-fable-5": _r(10, 50, 0.25),
    "claude-mythos-5-1": _r(10, 50, 0.25),
    "claude-haiku-4-5": _r(1, 5, 0.1),
}
ASSUMED = {"claude-fable-5-2": "claude-fable-5-1"}
HAIKU_SHORT = (0.10, 0.50, 0.01, 0.125, 0.20)    # prompt <= 100K
HAIKU_LONG = (0.50, 2.50, 0.05, 0.625, 1.0)      # prompt  > 100K


def base_model(m):
    if m in RATES or m == "claude-haiku-5-5" or m in ASSUMED:
        return m
    for k in list(RATES) + ["claude-haiku-5-5"] + list(ASSUMED):
        if m.startswith(k + "-20") or m.startswith(k + "["):
            return k
    return m


def rate_of(model, ctx, sonnet_cr=None):
    b = base_model(model or "")
    if b == "claude-haiku-5-5":
        return HAIKU_LONG if ctx > 100_000 else HAIKU_SHORT
    r = RATES.get(ASSUMED.get(b, b))
    if r is not None and sonnet_cr is not None and b == "claude-sonnet-5-5":
        r = (r[0], r[1], sonnet_cr, r[3], r[4])
    return r


def cost_of(model, inp, out, cw5, cw1, cr, ctx, sonnet_cr=None):
    r = rate_of(model, ctx, sonnet_cr)
    if r is None:
        return None
    return (inp * r[0] + out * r[1] + cr * r[2] + cw5 * r[3] + cw1 * r[4]) / 1e6


# ------------------------------------------------------------------ seat rules (copied from baseline collect.py / analyze.py)
SEAT_RE = re.compile(r'Seat:\s*\**\s*([A-Za-z][A-Za-z -]{1,24}?)\s*[\.\(\n,;:]')


def brief_seat(first_prompt, seat_line, human_turns):
    """analyze.py seat_of(): Seat line of the first prompt, then known brief openings. first_prompt is cut to 200 chars as in collect.py."""
    fp = (first_prompt or "")[:200]
    low = fp.lower()
    s = (seat_line or "").lower()
    if not s:
        m = re.search(r'seat:\s*\**\s*([a-z][a-z /-]{1,30})', low)
        if m:
            s = m.group(1)
        else:
            m = re.search(r'\b(reviewer|builder|planner|lead) seat\b', low)
            if m:
                s = m.group(1)
    if 'coordinator thread' in low[:120] or (OWNER and (OWNER + "'s live coordinator" in low[:160] or 'brought up as ' + OWNER in low[:120])):
        return 'coordinator'
    if s:
        if any(k in s for k in ('review', 'label', 'judge', 'comparer', 'blind', 'intent check', 'scorer', 'challeng')):
            return 'reviewer'
        if s.startswith('lead') and 'run' not in s:
            return 'lead'
        if any(k in s for k in ('build', 'driver', 'implement', 'worker', 'fetch', 'search', 'helper', 'reader', 'gate', 'browser', 'explor')):
            if 'research' in s:
                return 'planner'
            return 'builder'
        if any(k in s for k in ('plan', 'research', 'investig', 'design', 'analyst', 'synth')):
            return 'planner'
    if 'act as the implementation sub-agent' in low[:80]:
        return 'builder'
    if 'act as the review sub-agent' in low[:80]:
        return 'reviewer'
    if 'act as the research sub-agent' in low[:80] or 'act as the design sub-agent' in low[:80]:
        return 'planner'
    if human_turns:
        return 'owner-direct'
    return 'unattributed'


# seat table in ~/.claude/CLAUDE.md "Agent seats and models"
SEAT_TABLE = {
    "coordinator": ({"claude-opus-5-5"}, {"medium"}),
    "lead": ({"claude-opus-5-5"}, {"medium"}),
    "planner": ({"claude-sonnet-5-5"}, {"high"}),
    "reviewer": ({"claude-opus-5-5"}, {"medium"}),
    "builder": ({"claude-haiku-5-5", "claude-sonnet-5-5"}, {"xhigh", "high"}),   # haiku xhigh or sonnet high
}


def seat_conforms(seat, model, effort):
    ex = SEAT_TABLE.get(seat)
    if ex is None:
        return "n/a"
    ok_model = base_model(model) in ex[0]
    if seat == "builder":
        ok = (base_model(model) == "claude-haiku-5-5" and effort == "xhigh") or (base_model(model) == "claude-sonnet-5-5" and effort == "high")
    else:
        ok = ok_model and (effort in ex[1])
    if ok:
        return "yes"
    return "model-ok-effort-differs" if ok_model else "no"


# ------------------------------------------------------------------ kind of work
KIND_RULES = [   # ordered; first match wins. Text = thread title (or first 300 chars of the brief when no thread).
    ("browser", re.compile(r"browser|sign[- ]?in|passkey|chrome|computer[- ]use|1password|oauth|login|beeper", re.I)),
    ("triage", re.compile(r"triage|bugbot|bot (threads|review|comments)|automated review|pr feedback|review comments", re.I)),
    ("review", re.compile(r"^(blind |re-?|intent )?(review|re-?check|judge|label|compar|score|challenge|verify)|review round|\breview\b.*#\d+|findings? (label|review)|^label ", re.I)),
    ("research/audit", re.compile(r"research|audit|investigat|analy[sz]|measure|probe|survey|spend|compare|explor|why |diagnos|inventory|retro|assess|benchmark|eval(uat)?", re.I)),
    ("plan/design", re.compile(r"^(plan|design|draft|propose|intent|spec|outline)|\bplan\b|\bdesign\b|proposal|architecture|options", re.I)),
    ("build", re.compile(r"^(build|fix|implement|merge|deploy|release|gate|run|add|make|move|write|update|rebase|ship|wire|create|enable|set up|setup|migrate|refactor|clean|remove|bump|apply|install|publish|port|patch|rename|configure|test|land)|\bpr\b|#\d+|journey|gate", re.I)),
]
SEAT_KIND = {"reviewer": "review", "planner": "plan/design", "builder": "build", "coordinator": "coordination", "lead": "coordination"}


def classify_kind(seat, title, brief_text):
    txt = (title or "").strip() or (brief_text or "")[:300]
    for kind, rx in KIND_RULES:
        if rx.search(txt):
            # a reviewer/planner/builder seat that merely mentions a word keeps its seat's kind unless the title is explicit
            if kind in ("build", "plan/design") and seat in ("reviewer", "coordinator", "lead"):
                break
            if kind == "research/audit" and seat in ("coordinator",):
                break
            return kind
    base = seat.replace("subagent of ", "")
    return SEAT_KIND.get(base, "other")


# ------------------------------------------------------------------ T3
class T3:
    def __init__(self):
        c = sqlite3.connect("file:%s?mode=ro" % T3_DB, uri=True)
        c.execute("PRAGMA query_only=1")
        self.th = {}
        for tid, title, inst, pj in c.execute("select thread_id,title,provider_instance_id,payload_json from orchestration_v2_projection_threads"):
            p = json.loads(pj)
            lin = p.get("lineage") or {}
            self.th[tid] = dict(title=title or "", instance=inst or p.get("providerInstanceId"), parent=lin.get("parentThreadId"),
                                root=lin.get("rootThreadId"), model=(p.get("modelSelection") or {}).get("model"), created=p.get("createdAt"))
        self.native = {}
        for tid, inst, pj in c.execute("select thread_id,provider_instance_id,payload_json from orchestration_v2_projection_provider_threads"):
            p = json.loads(pj)
            nid = (p.get("nativeThreadRef") or {}).get("nativeId")
            if nid and tid in self.th:
                self.native.setdefault(nid, (tid, inst))
        self.seats = Seats(c)


def unit_seat(t3_seat, instance, own_brief, parent_brief=None):
    """(seat, where it came from) of one transcript. parent_brief is given for a Task subagent, which runs inside its parent: its seat is "subagent of <parent seat>".
    t3_seat is None when T3 does not know the thread. When it does and says the thread is no lead, the brief cannot make it one."""
    if t3_seat is not None:
        own_brief, parent_brief = ("unattributed" if seat == "lead" else seat for seat in (own_brief, parent_brief))
    source = "instance" if INSTANCE_SEAT.get(instance) else "thread" if t3_seat else "brief"
    if parent_brief is None:
        return t3_seat or own_brief, source
    return "subagent of " + (t3_seat or (parent_brief if parent_brief != "unattributed" else "no-seat")), source


def workstream_of(threads, is_lead, ws, tid):
    """Walk parentThreadId up from the thread: the coordinator's own thread -> 'coordinator'; else nearest lead ancestor's title; else 'unmapped:<root title>'.
    `ws` maps a thread id to a workstream name; it is empty now that no ledger is read."""
    seen, cur, lead_title, root = set(), tid, None, None
    while cur and cur not in seen:
        seen.add(cur)
        if cur in ws:
            return ws[cur], "mapped"
        d = threads.get(cur)
        if d is None:
            break
        if d["instance"] == "coordinator":
            return "coordinator", "coordinator-thread"
        if lead_title is None and is_lead(cur):
            lead_title = d["title"]
        root = d
        cur = d["parent"]
    if lead_title:
        return "lead:" + lead_title[:50], "lead-title"
    return "unmapped:" + ((root or {}).get("title") or "?")[:50], "unmapped"


# ------------------------------------------------------------------ scanning Claude Code transcripts
def walk_jsonl(root):
    for dp, dn, fn in os.walk(root):
        dn.sort()
        for f in sorted(fn):
            if f.endswith(".jsonl"):
                yield os.path.join(dp, f)


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def is_tool_result(ct):
    return isinstance(ct, list) and ct and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in ct)


def scan_claude(floor_ts, st):
    files, msgs, comps = [], {}, []
    for path in walk_jsonl(PROJECTS):
        try:
            if os.path.getmtime(path) < floor_ts:
                st["claude_files_skipped_mtime"] += 1
                continue
        except OSError:
            continue
        rel = os.path.relpath(path, PROJECTS).split(os.sep)
        is_sub = "subagents" in rel
        base = rel[-1][:-6]
        fm = dict(idx=len(files), path="/".join(rel), is_sub=is_sub, session=rel[1] if is_sub else base,
                  unit=("sub:%s/%s" % (rel[1], base)) if is_sub else base, cwd=None, entrypoint=None,
                  first_prompt=None, human=0, first_ts=None, proj=rel[0], abs=path)
        files.append(fm)
        st["claude_files_scanned"] += 1
        cur = {}
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"type":"assistant"' in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        st["claude_bad_lines"] += 1
                        continue
                    if r.get("type") != "assistant":
                        continue
                    m = r.get("message") or {}
                    ts = r.get("timestamp")
                    u = m.get("usage")
                    mid = m.get("id")
                    model = m.get("model")
                    if not ts or not u or not mid or model == "<synthetic>":
                        continue
                    fm["cwd"] = fm["cwd"] or r.get("cwd")
                    fm["entrypoint"] = fm["entrypoint"] or r.get("entrypoint")
                    fm["first_ts"] = fm["first_ts"] or ts
                    cc = u.get("cache_creation") or {}
                    cw = u.get("cache_creation_input_tokens") or 0
                    c1, c5 = cc.get("ephemeral_1h_input_tokens") or 0, cc.get("ephemeral_5m_input_tokens") or 0
                    if cw and not (c1 or c5):
                        if r.get("promptCacheRequested") == "1h":
                            c1 = cw
                        else:
                            c5 = cw
                    its = u.get("iterations") or []
                    msg_its = [it for it in its if it.get("type") == "message"]
                    adv = [it for it in its if it.get("type") == "advisor_message"]
                    inp, cr = u.get("input_tokens") or 0, u.get("cache_read_input_tokens") or 0
                    ctx = inp + c1 + c5 + cr
                    if len(msg_its) > 1:
                        st["multi_message_iterations"] += 1
                        cx = [(it.get("input_tokens") or 0) + (it.get("cache_read_input_tokens") or 0) + (it.get("cache_creation_input_tokens") or 0) for it in msg_its]
                        # context of one forward pass = the largest single iteration
                        ctx = max(cx)
                    row = dict(msgid=mid, ts=ts, model=model, inp=inp, cw1h=c1, cw5m=c5, cr=cr, out=u.get("output_tokens") or 0,
                               think=(u.get("output_tokens_details") or {}).get("thinking_tokens") or 0, ctx=ctx,
                               effort=r.get("effort"), ttl=r.get("promptCacheRequested"), n_iter=len(msg_its),
                               adv=[(it.get("model"), it.get("input_tokens") or 0, it.get("output_tokens") or 0,
                                     (it.get("cache_creation") or {}).get("ephemeral_5m_input_tokens") or 0,
                                     (it.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0,
                                     it.get("cache_read_input_tokens") or 0) for it in adv],
                               f=fm["idx"], after_compact=0)
                    old = cur.get(mid)
                    if old is not None:
                        st["claude_duplicate_lines"] += 1
                        if row["out"] < old["out"]:
                            continue
                        row["after_compact"] = old["after_compact"]
                    cur[mid] = row
                    if fm.get("_mark"):
                        row["after_compact"] = 1
                        fm["_mark"] = False
                elif '"compact_boundary"' in line and '"type":"system"' in line[:400]:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("subtype") == "compact_boundary":
                        cm = r.get("compactMetadata") or {}
                        comps.append(dict(f=fm["idx"], ts=r.get("timestamp"), trigger=cm.get("trigger"), pre=cm.get("preTokens") or 0, post=cm.get("postTokens") or 0))
                        fm["_mark"] = True
                else:
                    head = line[:600]
                    if '"type":"user"' in head:
                        if fm["first_prompt"] is None:
                            try:
                                r = json.loads(line)
                            except ValueError:
                                continue
                            if r.get("type") != "user":
                                continue
                            fm["cwd"] = fm["cwd"] or r.get("cwd")
                            fm["entrypoint"] = fm["entrypoint"] or r.get("entrypoint")
                            ct = (r.get("message") or {}).get("content")
                            if r.get("isCompactSummary") or r.get("isMeta") or is_tool_result(ct):
                                continue
                            t = text_of(ct)
                            if t.strip():
                                fm["first_prompt"] = t[:6000]
                                if r.get("turnOrigin") == "human":
                                    fm["human"] += 1
                        elif '"turnOrigin":"human"' in line and '"tool_result"' not in head and '"isMeta":true' not in line[:3000]:
                            fm["human"] += 1
        for k, rec in cur.items():
            old = msgs.get(k)
            if old is None:
                msgs[k] = rec
            else:
                st["claude_cross_file_duplicates"] += 1
                of = files[old["f"]]
                if (fm["first_ts"] or "9", fm["idx"]) < (of["first_ts"] or "9", of["idx"]):
                    msgs[k] = rec     # earliest file owns the request
    return files, msgs, comps


def head_first_prompt(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"type":"user"' not in line[:600]:
                    continue
                r = json.loads(line)
                ct = (r.get("message") or {}).get("content")
                if r.get("isCompactSummary") or r.get("isMeta") or is_tool_result(ct):
                    continue
                t = text_of(ct)
                if t.strip():
                    return t[:6000]
    except (OSError, ValueError):
        pass
    return None


# ------------------------------------------------------------------ Pi
def scan_pi(floor_ts, floor_ts_s, end_s, st):
    """Claude-model assistant messages from Pi sessions, plus a one-line tally of everything else."""
    files, msgs, other = [], {}, defaultdict(lambda: [0, 0, 0, 0, 0])
    for path in walk_jsonl(PI_ROOT):
        try:
            if os.path.getmtime(path) < floor_ts:
                continue
        except OSError:
            continue
        fm = dict(idx=len(files), path=path, first_prompt=None, first_ts=None, human=0, cwd=None)
        files.append(fm)
        st["pi_files_scanned"] += 1
        level = None
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                t = d.get("type")
                if t == "session":
                    fm["cwd"] = d.get("cwd")
                elif t == "thinking_level_change":
                    level = d.get("thinkingLevel")
                elif t == "message":
                    m = d.get("message") or {}
                    if m.get("role") == "user" and fm["first_prompt"] is None:
                        c = m.get("content")
                        fm["first_prompt"] = text_of(c)[:6000] if c else None
                        fm["human"] += 1
                    elif m.get("role") == "assistant":
                        u = m.get("usage") or {}
                        model = m.get("model") or ""
                        prov = m.get("provider") or ""
                        ts = d.get("timestamp")
                        if not ts:
                            continue
                        fm["first_ts"] = fm["first_ts"] or ts
                        if not model.startswith("claude-"):
                            if floor_ts_s <= ts[:19] <= end_s:
                                tt = other[(prov, model)]
                                tt[0] += 1
                                tt[1] += u.get("input") or 0
                                tt[2] += u.get("output") or 0
                                tt[3] += u.get("cacheRead") or 0
                                tt[4] += u.get("cacheWrite") or 0
                            continue
                        cw, c1 = u.get("cacheWrite") or 0, u.get("cacheWrite1h") or 0
                        # cacheWrite includes cacheWrite1h (sample row: cost = 50,660 x 1h rate); 5m = remainder
                        c5 = max(cw - c1, 0)
                        key = (m.get("responseId") or d.get("id"), ts, u.get("output") or 0)
                        row = dict(msgid="pi:%s:%s" % (key[0], ts), ts=ts, model=model, inp=u.get("input") or 0, cw1h=c1, cw5m=c5,
                                   cr=u.get("cacheRead") or 0, out=u.get("output") or 0, think=u.get("reasoning") or 0,
                                   ctx=(u.get("input") or 0) + cw + (u.get("cacheRead") or 0), effort=level, ttl="1h" if c1 else None,
                                   n_iter=1, adv=[], f=fm["idx"], after_compact=0)
                        old = msgs.get(row["msgid"])
                        if old is None or row["out"] > old["out"]:
                            msgs[row["msgid"]] = row
    return files, msgs, dict(other)


def scan_codex(floor_ts, start_s, end_s):
    tally = defaultdict(lambda: [0, 0, 0, 0, 0])   # model -> [requests, input, cached, output, files]
    nfiles = 0
    for path in walk_jsonl(CODEX_ROOT):
        try:
            if os.path.getmtime(path) < floor_ts:
                continue
        except OSError:
            continue
        nfiles += 1
        model = "?"
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"turn_context"' in line[:200] or '"type": "turn_context"' in line[:200]:
                    try:
                        model = (json.loads(line).get("payload") or {}).get("model") or model
                    except ValueError:
                        pass
                elif '"token_count"' in line[:300]:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    ts = str(d.get("timestamp") or "")[:19]
                    info = ((d.get("payload") or {}).get("info") or {}).get("last_token_usage")
                    if not info or not (start_s <= ts <= end_s):
                        continue
                    t = tally[model]
                    t[0] += 1
                    t[1] += info.get("input_tokens") or 0
                    t[2] += info.get("cached_input_tokens") or 0
                    t[3] += info.get("output_tokens") or 0
    return dict(tally), nfiles


# ------------------------------------------------------------------ build rows
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", default=os.path.join(os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116"), "spend-map"))
    ap.add_argument("--tables-only", action="store_true", help="skip the scan: rebuild tables.md/queries.md/summary.json from out/requests.sqlite")
    a = ap.parse_args()
    ts_of = lambda s: dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    start, end = ts_of(a.start), ts_of(a.end)
    start_s, end_s = start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")
    scan_from_s = min(start_s, BASE_START)
    floor = ts_of(scan_from_s + "Z").timestamp()
    os.makedirs(a.out, exist_ok=True)
    st = Counter()
    if a.tables_only:
        db = sqlite3.connect(os.path.join(a.out, "requests.sqlite"))
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("select * from req order by ts")]
        db.row_factory = None
        ustat = {}
        for r in rows:
            s_ = ustat.get(r["unit"])
            if s_ is None:
                ustat[r["unit"]] = dict(first_ts=r["ts"], first_ctx=r["ctx"], min_ctx=r["ctx"], max_ctx=r["ctx"], n=1)
            else:
                s_["n"] += 1
        old = json.load(open(os.path.join(a.out, "summary.json")))
        saved = dict(q22=old["q22"]["text"], q23=old["q23"]["text"])
        out_tables(db, rows, ustat, a, start_s, end_s, st, None, None, 0, [], [], saved=saved)
        return

    t3, ws = T3(), {}
    cfiles, cmsgs, ccomps = scan_claude(floor, st)
    pfiles, pmsgs, pi_other = scan_pi(floor, start_s, end_s, st)
    cdx, cdx_files = scan_codex(floor, start_s, end_s)

    inw = lambda ts: scan_from_s <= ts[:19] <= end_s
    units = {}

    def parent_main(fm):
        return next((x for x in cfiles if not x["is_sub"] and x["session"] == fm["session"]), None)

    def resolve_unit(fm, harness):
        """seat/thread/workstream/kind for one transcript file."""
        sess = fm.get("session")
        if harness == "claude":
            hit = t3.native.get(fm["session"])
            fp = fm["first_prompt"]
            human = fm["human"]
            if fm["is_sub"]:
                pm = parent_main(fm)
                pfp = pm["first_prompt"] if pm else head_first_prompt(os.path.join(PROJECTS, fm["proj"], fm["session"] + ".jsonl"))
                phuman = pm["human"] if pm else 0
        else:
            hit = t3.native.get(fm["path"])
            fp, human = fm["first_prompt"], fm["human"]
        sm = SEAT_RE.search((fp or "")[:6000])
        own_brief = brief_seat(fp, sm.group(1).strip().lower() if sm else None, human)
        tid = inst = None
        t3_seat = None
        title = ""
        if hit:
            tid, inst = hit
            title = t3.th[tid]["title"]
            inst = inst or t3.th[tid]["instance"]
            t3_seat = t3.seats.seat_of(tid, inst)
        if harness == "claude" and fm["is_sub"]:
            # a Task subagent's thread is its parent's thread
            psm = SEAT_RE.search((pfp or "")[:6000])
            pbrief = brief_seat(pfp, psm.group(1).strip().lower() if psm else None, phuman)
            seat, seat_src = unit_seat(t3_seat, inst, own_brief, pbrief)
            brief = own_brief if own_brief != "unattributed" else "helper of " + pbrief   # baseline rule
            instance_seat = "subagent of " + (INSTANCE_SEAT.get(inst) or "?")
        else:
            seat, seat_src = unit_seat(t3_seat, inst, own_brief)
            brief = own_brief
            instance_seat = INSTANCE_SEAT.get(inst) or ("(%s)" % inst if inst else "(no thread)")
        if tid:
            wsname, how = workstream_of(t3.th, t3.seats.is_lead, ws, tid)
        else:
            wsname, how = "no-thread:" + ("pi" if harness == "pi" else (fm.get("entrypoint") or "?")), "none"
        kind = classify_kind(seat, title, fp)
        return dict(unit=fm.get("unit") or fm["path"], session=sess or fm["path"], harness=harness, is_sub=int(bool(fm.get("is_sub"))),
                    seat=seat, seat_inst=instance_seat, seat_brief=brief, instance=inst or "", seat_src=seat_src,
                    thread=tid or "", title=title[:90], workstream=wsname, ws_how=how, kind=kind, cwd=fm.get("cwd") or "",
                    entrypoint=fm.get("entrypoint") or "", first_ts=None, brief_head=(fp or "")[:160].replace("\n", " "))

    rows = []
    ucache = {}
    for harness, files, msgs in (("claude", cfiles, cmsgs), ("pi", pfiles, pmsgs)):
        for k, r in msgs.items():
            if not inw(r["ts"]):
                continue
            fm = files[r["f"]]
            key = (harness, fm["idx"])
            u = ucache.get(key)
            if u is None:
                u = ucache[key] = resolve_unit(fm, harness)
            c = cost_of(r["model"], r["inp"], r["out"], r["cw5m"], r["cw1h"], r["cr"], r["ctx"])
            c20 = cost_of(r["model"], r["inp"], r["out"], r["cw5m"], r["cw1h"], r["cr"], r["ctx"], 0.20)
            if c is None:
                st["unpriced_requests"] += 1
                st["unpriced_model_" + str(r["model"])] += 1
            ac = 0.0
            adv_in = adv_out = adv_cached = 0
            adv_model = ""
            for am, ai, ao, aw5, aw1, acr in r["adv"]:
                x = cost_of(am or "", ai, ao, aw5, aw1, acr, ai + aw5 + aw1 + acr)
                ac += x or 0.0
                adv_in += ai + aw5 + aw1
                adv_cached += acr
                adv_out += ao
                adv_model = am or adv_model
            rows.append(dict(msgid=r["msgid"], ts=r["ts"], session=u["session"], unit=u["unit"], harness=harness, is_sub=u["is_sub"],
                             thread=u["thread"], instance=u["instance"], seat=u["seat"], seat_inst=u["seat_inst"], seat_brief=u["seat_brief"],
                             seat_src=u["seat_src"], model=r["model"], effort=r["effort"] or "", ttl=r["ttl"] or "", workstream=u["workstream"],
                             ws_how=u["ws_how"], kind=u["kind"], title=u["title"], inp=r["inp"], out=r["out"], cw5m=r["cw5m"], cw1h=r["cw1h"], cr=r["cr"],
                             ctx=r["ctx"], think=r["think"], cost=round(c, 6) if c is not None else 0.0, cost_s20=round(c20, 6) if c20 is not None else 0.0,
                             adv_n=len(r["adv"]), adv_cost=round(ac, 6), adv_model=adv_model, adv_in=adv_in, adv_out=adv_out, adv_cached=adv_cached,
                             after_compact=r["after_compact"], n_iter=r["n_iter"]))
    rows.sort(key=lambda x: x["ts"])
    # unit start (first request seen in the scanned span), first and smallest context
    ustat = {}
    for r in rows:
        s = ustat.get(r["unit"])
        if s is None:
            ustat[r["unit"]] = dict(first_ts=r["ts"], first_ctx=r["ctx"], min_ctx=r["ctx"], max_ctx=r["ctx"], n=1)
        else:
            s["n"] += 1
            s["min_ctx"] = min(s["min_ctx"], r["ctx"])
            s["max_ctx"] = max(s["max_ctx"], r["ctx"])
    # a unit's real start can be before the scanned span; use the file's own first timestamp when known
    first_in_file = {}
    for harness, files in (("claude", cfiles), ("pi", pfiles)):
        for fm in files:
            first_in_file[(harness, fm.get("unit") or fm["path"])] = fm["first_ts"]
    for r in rows:
        r["unit_start"] = first_in_file.get((r["harness"], r["unit"])) or ustat[r["unit"]]["first_ts"]
        r["seq_first"] = 1 if r["ts"] == ustat[r["unit"]]["first_ts"] else 0

    # ---- requests.jsonl.gz
    with gzip.open(os.path.join(a.out, "requests.jsonl.gz"), "wt", encoding="utf-8", compresslevel=6) as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")

    # ---- requests.sqlite
    dbp = os.path.join(a.out, "requests.sqlite")
    if os.path.exists(dbp):
        os.remove(dbp)
    db = sqlite3.connect(dbp)
    cols = list(rows[0].keys()) + []
    db.execute("create table req (%s)" % ", ".join("%s %s" % (c, "REAL" if c in ("cost", "cost_s20", "adv_cost") else ("INT" if isinstance(rows[0][c], int) else "TEXT")) for c in cols))
    db.executemany("insert into req values (%s)" % ",".join("?" * len(cols)), [[r[c] for c in cols] for r in rows])
    db.execute("create table units (unit text primary key, unit_start text, harness text, seat text, seat_brief text, workstream text, kind text, "
               "n int, first_ctx int, min_ctx int, max_ctx int, cost real)")
    seen_u = {}
    for r in rows:
        if r["unit"] not in seen_u:
            seen_u[r["unit"]] = r
    for un, r0 in seen_u.items():
        s_ = ustat[un]
        db.execute("insert into units values (?,?,?,?,?,?,?,?,?,?,?,?)", (un, r0["unit_start"], r0["harness"], r0["seat"], r0["seat_brief"], r0["workstream"],
                   r0["kind"], s_["n"], s_["first_ctx"], s_["min_ctx"], s_["max_ctx"], 0.0))
    db.execute("update units set cost = (select sum(cost) from req where req.unit = units.unit)")
    db.execute("create table comp (unit text, seat text, seat_brief text, ts text, trigger text, pre int, post int)")
    seen_comp = set()
    for c in ccomps:
        ck = (c["ts"], c["pre"], c["post"])
        if ck in seen_comp:    # copied histories repeat compact_boundary lines across files
            st["compaction_duplicates_dropped"] += 1
            continue
        seen_comp.add(ck)
        fm = cfiles[c["f"]]
        u = ucache.get(("claude", fm["idx"]))
        if u is None:
            u = ucache[("claude", fm["idx"])] = resolve_unit(fm, "claude")
        if c["ts"] and scan_from_s <= c["ts"][:19] <= end_s:
            db.execute("insert into comp values (?,?,?,?,?,?,?)", (u["unit"], u["seat"], u["seat_brief"], c["ts"], c["trigger"], c["pre"], c["post"]))
    db.commit()

    out_tables(db, rows, ustat, a, start_s, end_s, st, pi_other, cdx, cdx_files, cfiles, pfiles)


# ------------------------------------------------------------------ tables
def fnum(x):
    if x is None:
        return ""
    if isinstance(x, float) and abs(x) < 1e6 and not float(x).is_integer():
        return "%.2f" % x if abs(x) < 100 else "%.0f" % x
    x = float(x)
    for lim, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(x) >= lim:
            return "%.2f%s" % (x / lim, suf)
    return "%.0f" % x


def md(headers, rows, money=(), pct=()):
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for r in rows:
        cells = []
        for h, v in zip(headers, r):
            if v is None:
                cells.append("")
            elif h in money:
                cells.append("$%s" % format(round(v), ","))
            elif h in pct:
                cells.append("%.1f%%" % v)
            elif isinstance(v, str):
                cells.append(v.replace("|", "/"))
            else:
                cells.append(fnum(v))
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def p_sql(group, where, pcts=(0.5, 0.9)):
    """nearest-rank percentiles of ctx per group (smallest value whose rank >= p*n)."""
    sel = ", ".join("min(case when rn >= %s*n then ctx end)" % p for p in pcts)
    return ("with r as (select %s as g, ctx, row_number() over (partition by %s order by ctx) rn, count(*) over (partition by %s) n from req where %s) "
            "select g, %s from r group by g" % (group, group, group, where, sel))


class Out:
    def __init__(self, db, outdir, st):
        self.db, self.dir, self.st = db, outdir, st
        self.tables, self.queries, self.n = [], [], 0
        self.json = {}

    def q(self, qid, title, sql, headers, window="", money=(), pct=(), post=None, note="", limit=None):
        cur = self.db.execute(sql)
        rows = [list(r) for r in cur.fetchall()]
        if post:
            rows = post(rows)
        shown = rows[:limit] if limit else rows
        self.tables.append("## %s %s  [window: %s]\n\n```sql\n%s\n```\n\n%s\n\n%s\n" % (qid, title, window, sql.strip(), md(headers, shown, money, pct),
                                                                                       ("(%d rows, first %d shown)\n" % (len(rows), limit) if limit and len(rows) > limit else "") + note))
        self.queries.append("- **%s** %s  [window: %s]. SQL over data/requests.sqlite (table req/units/comp), output in data/tables.md under `## %s`.\n  ```sql\n  %s\n  ```" % (
            qid, title, window, qid, sql.strip().replace("\n", "\n  ")))
        self.json[qid] = dict(title=title, window=window, headers=headers, rows=rows)
        return rows

    def text(self, qid, title, body, definition, window=""):
        self.tables.append("## %s %s  [window: %s]\n\n%s\n" % (qid, title, window, body))
        self.queries.append("- **%s** %s  [window: %s]. Computed in Python (definition below), output in data/tables.md under `## %s`.\n  %s" % (qid, title, window, qid, definition))
        self.json[qid] = dict(title=title, window=window, text=body)


def out_tables(db, rows, ustat, a, start_s, end_s, st, pi_other, cdx, cdx_files, cfiles, pfiles, saved=None):
    O = Out(db, a.out, st)
    S, E = start_s, end_s
    pred = lambda lo, hi=E: "(substr(ts,1,19) >= '%s' and substr(ts,1,19) <= '%s')" % (lo, hi)
    CS = max(S, COMPLETE_FROM)
    W = {"7d": pred(S), "complete": pred(CS), "baseline-rerun": pred(BASE_START, BASE_END)}
    WN = {"7d": "%s..%s (window)" % (S, E), "complete": "%s..%s (complete window)" % (CS, E),
          "baseline-rerun": "%s..%s (published baseline window, rerun)" % (BASE_START, BASE_END)}
    COSTSHARE = "round(100.0*sum(cost)/(select sum(cost) from req where %s),1)"
    H_AGG = ["req", "fresh in", "cache write 5m", "cache write 1h", "cache read", "output", "avg ctx", "cost", "share"]

    def agg(group, w, order="sum(cost) desc", extra_where=""):
        wh = "%s %s" % (W[w], extra_where)
        return ("select %s, count(*), sum(inp), sum(cw5m), sum(cw1h), sum(cr), sum(out), round(avg(ctx)), round(sum(cost),2), %s from req where %s group by 1 order by %s"
                % (group, COSTSHARE % W[w], wh, order))

    # ---- q01 totals + parser proof
    sql = ("select '%s', count(*), count(distinct unit), sum(inp), sum(cw5m)+sum(cw1h), sum(cr), sum(out), round(avg(ctx)), round(sum(cost),2), round(sum(cost_s20),2), round(sum(adv_cost),2) from req where %%s and harness='%s'")
    parts = []
    for w in ("7d", "complete", "baseline-rerun"):
        for hz in ("claude", "pi"):
            parts.append(sql % (w + "/" + hz, hz) % W[w])
    O.q("q01", "Totals by window and harness (cost = main-thread cost at list rates; adv = advisor-tool cost, separate)", " union all ".join(parts),
        ["window/harness", "req", "units", "fresh in", "cache write", "cache read", "output", "avg ctx", "cost", "cost if Sonnet cr $0.20", "advisor cost"], "all three",
        money=("cost", "cost if Sonnet cr $0.20", "advisor cost"))
    bl = [x or 0 for x in db.execute("select count(*), count(distinct unit), sum(cr), sum(cw5m)+sum(cw1h), sum(out), avg(ctx) from req where %s and harness='claude'" % W["baseline-rerun"]).fetchone()]  # 0 when this machine has no transcripts from the baseline window
    B = BASELINE_PUBLISHED
    body = md(["metric", "this parser", "published baseline", "ratio"], [
        ["requests", bl[0], B["requests"], bl[0] / B["requests"]], ["transcript files (units)", bl[1], B["files"], bl[1] / B["files"]],
        ["cache read", bl[2], B["cache_read"], bl[2] / B["cache_read"]], ["cache write", bl[3], B["cache_write"], bl[3] / B["cache_write"]],
        ["output", bl[4], B["output"], bl[4] / B["output"]], ["avg prompt (ctx)", bl[5], 192910, bl[5] / 192910]])
    O.text("q02", "Parser proof: baseline window rerun on this parser vs the published numbers", body,
           "Same rows as q01 'baseline-rerun/claude' (requests, cache read, cache write 5m+1h, output, mean of inp+cw+cr), against analyze.py's published Total row (34503 requests, 784 files, 6.52B cache read, 132.45M cache write, 26.10M output, 192.91K avg prompt). Window 2026-11-11T18:07:51..2026-11-13T01:14:00 UTC.", "baseline-rerun")

    # ---- by seat, by seat_brief, by model, by kind, by day
    for w in ("7d", "complete"):
        sfx = "a" if w == "7d" else "b"
        O.q("q03" + sfx, "By seat (the T3 thread's seat where the thread is known, else brief Seat line; Task subagents as 'subagent of <seat>')", agg("seat", w), ["seat"] + H_AGG, WN[w], money=("cost",), pct=("share",))
        O.q("q04" + sfx, "By model", agg("model", w), ["model"] + H_AGG, WN[w], money=("cost",), pct=("share",))
    for w in ("7d", "complete", "baseline-rerun"):
        sfx = {"7d": "a", "complete": "b", "baseline-rerun": "c"}[w]
        O.q("q05" + sfx, "By seat as the baseline reads it (brief Seat line, helpers as 'helper of <seat>')", agg("seat_brief", w), ["seat (brief)"] + H_AGG, WN[w], money=("cost",), pct=("share",))
    O.q("q06", "Seat as T3 instance vs seat as the brief says (cost, 7d). Rows = instance seat, columns = brief seat",
        "select seat_inst, seat_brief, count(*), round(sum(cost),2) from req where %s group by 1,2 order by 4 desc" % W["7d"], ["T3 instance seat", "brief seat", "req", "cost"], WN["7d"], money=("cost",), limit=40)

    # seat x model x effort with conformity to the seat table
    def conf(rows_):
        tot = sum(r[4] for r in rows_) or 1
        out = []
        for r in rows_:
            seat, model, effort = r[0], r[1], r[2]
            base_seat = seat.replace("subagent of ", "")
            cf = seat_conforms(base_seat, model, effort) if not seat.startswith("subagent of ") and r[8] == "instance" else ("n/a (brief seat)" if not seat.startswith("subagent of ") else "n/a (subagent)")
            out.append(r[:8] + [cf])
        return out
    for w in ("7d", "complete"):
        sfx = "a" if w == "7d" else "b"
        sql = ("select seat, model, effort, seat_src, count(*), round(sum(cost),2), %s, round(avg(ctx)), round(100.0*sum(cost)/(select sum(cost) from req r2 where r2.seat=req.seat and %s),1) from req where %s group by seat, model, effort, seat_src order by sum(cost) desc"
               % (COSTSHARE % W[w], W[w], W[w]))
        O.q("q07" + sfx, "Seat x model x effort x how the seat is known; last column checks it against the seat table (main sessions of the five seats only)", sql,
            ["seat", "model", "effort", "seat source", "req", "cost", "share of all", "avg ctx", "share of seat", "matches seat table?"] , WN[w], money=("cost",), pct=("share of all", "share of seat"),
            post=lambda rs: [r + [(seat_conforms(r[0], r[1], r[2]) if r[0] in SEAT_TABLE else "n/a")] for r in rs], limit=45)
    for w in ("7d", "complete"):
        sfx = "a" if w == "7d" else "b"
        O.q("q08" + sfx, "By workstream (top 15 by cost). Workstream = the nearest lead ancestor's title, found by walking parentThreadId up", agg("workstream", w) , ["workstream"] + H_AGG, WN[w], money=("cost",), pct=("share",), limit=15)
        O.q("q09" + sfx, "By kind of work", agg("kind", w), ["kind"] + H_AGG, WN[w], money=("cost",), pct=("share",))
    O.q("q09c", "Kind of work x seat (cost, 7d)", "select kind, seat, count(*), round(sum(cost),2) from req where %s group by 1,2 order by 4 desc" % W["7d"], ["kind", "seat", "req", "cost"], WN["7d"], money=("cost",), limit=40)
    def conf_post(rs):
        out = {}
        for d, seat, model, effort, n, c in rs:
            k = (d, seat)
            o = out.setdefault(k, [0, 0, 0.0, 0.0])
            ok = seat_conforms(seat, model, effort) == "yes"
            o[0] += n
            o[1] += 0 if ok else n
            o[2] += c
            o[3] += 0.0 if ok else c
        return [[d, seat, o[0], o[1], 100.0 * o[1] / o[0], o[3]] for (d, seat), o in sorted(out.items())]
    O.q("q07c", "Requests off the seat table by PST day and seat (main sessions; table: coordinator/lead/reviewer Opus 5.5 medium, planner Sonnet 5.5 high, builder Haiku 5.5 xhigh or Sonnet 5.5 high)",
        "select date(datetime(ts,'-8 hours')), seat, model, effort, count(*), round(sum(cost),2) from req where %s and seat in ('coordinator','lead','reviewer','planner','builder') and harness='claude' group by 1,2,3,4" % W["7d"],
        ["day", "seat", "req", "req off table", "% off table", "cost of those"], WN["7d"], money=("cost of those",), pct=("% off table",), post=conf_post)
    O.q("q07d", "What the off-table requests ran (7d, main sessions of the five seats, complete-window days only)",
        "select seat, model, effort, count(*), round(sum(cost),2), min(date(datetime(ts,'-8 hours'))), max(date(datetime(ts,'-8 hours'))) from req where %s and seat in ('coordinator','lead','reviewer','planner','builder') and harness='claude' group by 1,2,3" % W["complete"],
        ["seat", "model", "effort", "req", "cost", "first day", "last day"], WN["complete"], money=("cost",),
        post=lambda rs: sorted([r for r in rs if seat_conforms(r[0], r[1], r[2]) != "yes"], key=lambda r: -r[4]))
    O.q("q10", "Per PST day (UTC-8). First and last day are partial", 
        "select date(datetime(ts,'-8 hours')) d, count(*), sum(cr), sum(cw5m)+sum(cw1h), sum(out), round(avg(ctx)), round(sum(cost),2), round(sum(cost)/count(*),4), round(100.0*sum(ctx>300000)/count(*),1), round(sum(adv_cost),2) from req where %s group by 1 order by 1" % W["7d"],
        ["day", "req", "cache read", "cache write", "output", "avg ctx", "cost", "cost per req", "% req >300K ctx", "advisor cost"], WN["7d"], money=("cost", "advisor cost"), pct=("% req >300K ctx",))
    O.q("q10b", "Per PST day x seat: cost and average context (instance seats only; 7d)",
        "select date(datetime(ts,'-8 hours')) d, seat, count(*), round(avg(ctx)), round(sum(cost),2) from req where %s and seat in ('lead','builder','planner','reviewer','coordinator') group by 1,2 order by 2,1" % W["7d"],
        ["day", "seat", "req", "avg ctx", "cost"], WN["7d"], money=("cost",))

    # ---- context
    for w in ("7d", "complete"):
        sfx = "a" if w == "7d" else "b"
        sql = ("select a.seat, a.req, a.avg, p.p50, p.p90, a.mx, a.over300, round(100.0*a.over300/a.req,1) from "
               "(select seat, count(*) req, round(avg(ctx)) avg, max(ctx) mx, sum(ctx>300000) over300 from req where %s group by seat) a "
               "join (%s) p on p.g = a.seat order by a.req desc" % (W[w], p_sql("seat", W[w]).replace("select g, ", "select g, ").replace("group by g", "group by g").replace("min(case when rn >= 0.5*n then ctx end), min(case when rn >= 0.9*n then ctx end)", "min(case when rn >= 0.5*n then ctx end) p50, min(case when rn >= 0.9*n then ctx end) p90")))
        O.q("q11" + sfx, "Context size per request by seat (ctx = fresh input + cache write + cache read of one forward pass). p50/p90 are nearest-rank", sql,
            ["seat", "req", "avg ctx", "p50", "p90", "max", "req >300K", "% req >300K"], WN[w], pct=("% req >300K",))
        sql = ("with u as (select unit, seat, max(ctx) mx, sum(cost) c from req where %s group by unit), "
               "o as (select unit, sum(cost) c3 from req where %s and ctx>300000 group by unit) "
               "select u.seat, count(*) units, sum(u.mx>300000) over_units, round(sum(case when u.mx>300000 then u.c end),2) whole_cost, round(100.0*sum(case when u.mx>300000 then u.c end)/sum(u.c),1) whole_share, "
               "round(coalesce(sum(o.c3),0),2) cost_above, round(100.0*coalesce(sum(o.c3),0)/sum(u.c),1) above_share from u left join o on o.unit=u.unit group by u.seat order by sum(u.c) desc"
               % (W[w], W[w]))
        O.q("q12" + sfx, "Units (one transcript file = one context) that went above 300K context: how many, whole-unit cost and its share, and the cost of just the requests above 300K", sql,
            ["seat", "units", "units >300K", "their whole cost", "share of seat cost", "cost of reqs >300K", "share of seat cost "], WN[w], money=("their whole cost", "cost of reqs >300K"), pct=("share of seat cost", "share of seat cost "))
        sql = ("select 'ALL', round(sum(case when ctx>300000 then 1 end)*100.0/count(*),1), round(100.0*sum(case when ctx>300000 then cost end)/sum(cost),1), count(distinct case when ctx>300000 then unit end), count(distinct unit), "
               "round(sum(case when ctx>300000 then cost end)), round(sum(cost)) from req where %s" % W[w])
        O.q("q12c" + sfx, "All seats: share of requests and of cost at ctx > 300K", sql, ["", "% req >300K", "% cost on reqs >300K", "units that reached >300K", "units", "cost >300K", "cost"], WN[w], pct=("% req >300K", "% cost on reqs >300K"), money=("cost >300K", "cost"))
        # cache
        sql = ("select seat, count(*), round(100.0*sum(cr)/(sum(cr)+sum(cw5m)+sum(cw1h)+sum(inp)),2) hit, sum(cw5m)+sum(cw1h) cw, sum(cr) cr, round(1.0*sum(cr)/nullif(sum(cw5m)+sum(cw1h),0),1) rw, "
               "round(100.0*sum(cw1h)/nullif(sum(cw5m)+sum(cw1h),0),1) pct1h, sum(cw5m), sum(cw1h) from req where %s group by seat order by sum(cost) desc" % W[w])
        O.q("q13" + sfx, "Cache by seat: hit rate = read / (read + write + fresh input); read:write ratio; share of writes that are 1-hour", sql,
            ["seat", "req", "hit rate %", "cache write", "cache read", "read per write", "% of writes 1h", "write 5m", "write 1h"], WN[w], pct=("hit rate %", "% of writes 1h"))
        O.q("q13c" + sfx, "Cache write cost vs read cost vs output cost vs fresh input (list $, all seats)",
            "select 'all', round(sum(cr*(case when model like '%%sonnet-5-5' then 0.10 when model like '%%opus-5-5' then 0.20 when model like '%%haiku-5-5' then 0.01 else 0.25 end))/1e6), "
            "round(sum(cw5m*(case when model like '%%sonnet-5-5' then 2.5 when model like '%%opus-5-5' then 5 when model like '%%haiku-5-5' then 0.125 else 12.5 end)+cw1h*(case when model like '%%sonnet-5-5' then 4 when model like '%%opus-5-5' then 8 when model like '%%haiku-5-5' then 0.2 else 20 end))/1e6), "
            "round(sum(out*(case when model like '%%sonnet-5-5' then 10 when model like '%%opus-5-5' then 20 when model like '%%haiku-5-5' then 0.5 else 50 end))/1e6), round(sum(cost)) from req where %s and harness='claude'" % W[w],
            ["", "cache read $", "cache write $", "output $", "total $ (haiku long tier and fresh input excluded from parts)"], WN[w], money=("cache read $", "cache write $", "output $", "total $ (haiku long tier and fresh input excluded from parts)"))
        # compactions
        sql = ("select c.seat, count(*), sum(c.trigger='auto'), sum(c.trigger='manual'), cast(avg(c.pre) as int), max(c.pre), "
               "round(1000.0*count(*)/(select count(*) from req r where r.seat=c.seat and %s),2) from comp c where %s group by c.seat order by count(*) desc"
               % (W[w], W[w].replace("ts", "c.ts")))
        O.q("q14" + sfx, "Compactions by seat (compact_boundary records); per 1000 requests of that seat", sql,
            ["seat", "compactions", "auto", "manual", "avg tokens before", "max before", "per 1000 req"], WN[w])
    O.q("q15", "Compaction size before the cut by day, instance seats (does the 300K window show: pre-compaction size)",
        "select date(datetime(ts,'-8 hours')), count(*), cast(avg(pre) as int), cast(max(pre) as int), sum(pre>300000) from comp where %s group by 1 order by 1" % W["7d"].replace("ts", "ts"),
        ["day", "compactions", "avg before", "max before", "before >300K"], WN["7d"])

    # ---- before / after (per seat, brief seat for both sides)
    base_w = W["baseline-rerun"]
    after_w = "substr(ts,1,19) >= '%s' and substr(ts,1,19) <= '%s'" % (NEW_COHORT_START, E)
    sub = lambda cohort: ("select seat_brief, '%s' cohort, ts, ctx, cr, cw5m, cw1h, out, cost, unit, harness from req where harness='claude' and %%s" % cohort)
    unions = " union all ".join([
        sub("1 baseline (11-11T18:07..11-13T01:14, all units)") % base_w,
        sub("2 after, units started after #370/#373 live") % (after_w + " and substr(unit_start,1,19) >= '%s'" % NEW_COHORT_START),
        sub("3 after, units already running at that time") % (after_w + " and substr(unit_start,1,19) < '%s'" % NEW_COHORT_START)])
    sql = ("with x as (%s), p as (select seat_brief sb, cohort ch, ctx, row_number() over (partition by seat_brief, cohort order by ctx) rn, count(*) over (partition by seat_brief, cohort) n from x) "
           "select x.seat_brief, x.cohort, count(*) req, round(avg(x.ctx)) avg_ctx, (select min(ctx) from p where p.sb=x.seat_brief and p.ch=x.cohort and p.rn>=0.9*p.n) p90, "
           "round(avg(x.cr)) cr_per, round(avg(x.cw5m+x.cw1h)) cw_per, round(avg(x.out)) out_per, round(avg(x.cost),4) cost_per, round(100.0*avg(x.ctx>300000),1) over300, round(sum(x.cost)) cost "
           "from x group by 1,2 order by 1,2" % unions)
    O.q("q16", "Before vs after per seat (brief seat for both sides; Claude Code only). Per-request figures, not totals, because the windows differ in length", sql,
        ["seat (brief)", "cohort", "req", "avg ctx", "p90 ctx", "cache read / req", "cache write / req", "output / req", "cost / req", "% req >300K", "cost"], "baseline 11-11T18:07..11-13T01:14 vs after 11-13T07:15:44..end",
        money=("cost",), pct=("% req >300K",), post=lambda rs: [r for r in rs if r[0] in ("lead", "builder", "reviewer", "coordinator", "planner")])
    sql = ("select c.seat_brief, case when u.unit_start >= '%s' then 'after (new units)' else 'old units' end, count(*), cast(avg(c.pre) as int) from comp c join units u on u.unit=c.unit where %s group by 1,2"
           % (NEW_COHORT_START, after_w.replace("ts", "c.ts")))
    O.q("q16b", "Compactions after the change by seat (brief) and unit age; baseline compactions are in q14 style rerun below", sql, ["seat (brief)", "units", "compactions", "avg before"], "after 11-13T07:15:44..end")
    O.q("q16c", "Baseline-window compactions by seat (brief)", "select seat_brief, count(*), cast(avg(pre) as int), max(pre), sum(trigger='auto') from comp where %s group by 1 order by 2 desc" % base_w.replace("ts", "ts"),
        ["seat (brief)", "compactions", "avg before", "max before", "auto"], "baseline-rerun")
    # per change: units started before vs after, first request and smallest prompt
    chg_rows = []
    for name, t in CHANGES:
        seats = ("coordinator",) if any(k in name for k in ("#530", "#567", "#581", "#728")) else ("coordinator", "lead", "builder", "planner", "reviewer")
        for sb in seats:
            for lab, cond in (("before", "unit_start >= '%s' and unit_start < '%s'" % (CHANGES_FROM, t)), ("after", "unit_start >= '%s'" % t)):
                rws = db.execute("select first_ctx, min_ctx, n, max_ctx from units where harness='claude' and seat=? and %s and substr(unit,1,4) != 'sub:'" % cond, (sb,)).fetchall()
                if not rws:
                    chg_rows.append([name, t, sb, lab, 0, None, None, None, None])
                    continue
                fc = sorted(r[0] for r in rws)
                mc = sorted(r[1] for r in rws)
                chg_rows.append([name, t, sb, lab, len(rws), int(statistics.median(fc)), int(statistics.median(mc)), int(statistics.median(r[2] for r in rws)), int(statistics.median(r[3] for r in rws))])
    O.text("q17", "Per change: median first-request prompt, median smallest prompt, median requests per unit, median largest prompt, for main sessions that started before / after the change went live (before = from 11-12T00:00Z)",
           md(["change", "live (UTC)", "seat", "cohort", "sessions", "median first prompt", "median smallest prompt", "median requests", "median max prompt"], chg_rows),
           "units table (data/requests.sqlite): main sessions (unit not 'sub:') with harness claude and seat as in q03, split by unit_start < / >= live time, medians in Python (statistics.median). 'first prompt' = ctx of the unit's first request seen in the scan; 'smallest prompt' = min ctx.", "complete before / after")
    O.q("q17b", "Coordinator sessions in the 7d window: start and first-request prompt", "select unit_start, substr(unit,1,10), n, first_ctx, min_ctx, max_ctx from units where seat in ('coordinator') and harness='claude' and substr(unit_start,1,19) >= '%s' and substr(unit_start,1,19) <= '%s' order by unit_start" % (S, E), ["start", "session", "req", "first ctx", "min ctx", "max ctx"], WN["7d"])

    # ---- coverage, advisor, units
    for w in ("7d", "complete"):
        sfx = "a" if w == "7d" else "b"
        O.q("q18" + sfx, "Coverage: requests and cost with no T3 thread, and how the workstream was found", 
            "select ws_how, harness, count(*), round(sum(cost),2), round(100.0*sum(cost)/(select sum(cost) from req where %s),1) from req where %s group by 1,2 order by 4 desc" % (W[w], W[w]),
            ["workstream found by", "harness", "req", "cost", "% of cost"], WN[w], money=("cost",), pct=("% of cost",))
        O.q("q19" + sfx, "Advisor-tool cost by seat (separate from main cost; priced at the advisor's model)", 
            "select seat, sum(adv_n), round(sum(adv_cost),2), round(sum(cost),2), round(100.0*sum(adv_cost)/sum(cost),1) from req where %s group by 1 having sum(adv_n)>0 order by 3 desc" % W[w],
            ["seat", "advisor calls billed", "advisor cost", "seat main cost", "advisor % of main"], WN[w], money=("advisor cost", "seat main cost"), pct=("advisor % of main",))
    O.q("q20", "Top 15 units (transcripts) by cost, 7d", "select seat, substr(unit,1,14), count(*), max(ctx), round(sum(cost),2), workstream, kind from req where %s group by unit order by sum(cost) desc limit 15" % W["7d"], ["seat", "unit", "req", "max ctx", "cost", "workstream", "kind"], WN["7d"], money=("cost",))
    O.q("q21", "Task-tool subagents vs main sessions (7d)", "select case when is_sub=1 then 'subagent' else 'main' end, harness, count(*), round(sum(cost),2), round(100.0*sum(cost)/(select sum(cost) from req where %s),1), round(avg(ctx)) from req where %s group by 1,2" % (W["7d"], W["7d"]),
        ["kind", "harness", "req", "cost", "share", "avg ctx"], WN["7d"], money=("cost",), pct=("share",))
    # non-Claude lines
    if saved:
        O.text("q22", "Pi non-Claude models and Codex, one line each (not priced: no list rates for these)", saved["q22"].split("\n\n", 1)[-1] if "\n\n" in saved["q22"] else saved["q22"],
               "Pi: assistant messages whose model does not start with claude-, summed by provider/model. Codex: token_count events' last_token_usage inside the 7-day window, model from the nearest earlier turn_context. (Text carried over from the scan run; the scan is not repeated in --tables-only mode.)", WN["7d"])
        pi_other, cdx = {}, {}
    pi_lines = "; ".join("%s/%s: %s req, input %s, output %s, cache read %s" % (k[0], k[1], fnum(v[0]), fnum(v[1]), fnum(v[2]), fnum(v[3])) for k, v in sorted(pi_other.items(), key=lambda kv: -kv[1][0]))
    cx_lines = "; ".join("%s: %s requests, input %s (cached %s), output %s" % (m, fnum(v[0]), fnum(v[1]), fnum(v[2]), fnum(v[3])) for m, v in sorted(cdx.items(), key=lambda kv: -kv[1][0]))
    if not saved:
      O.text("q22", "Pi non-Claude models and Codex, one line each (not priced: no list rates for these)", "- Pi non-Claude: %s\n- Codex (%d session files modified in window): %s" % (pi_lines or "none", cdx_files, cx_lines or "none"),
           "Pi: assistant messages whose model does not start with claude-, summed by provider/model. Codex: token_count events' last_token_usage inside the 7-day window, model from the nearest earlier turn_context.", WN["7d"])
    # price sensitivity + unpriced
    O.text("q23", "Parse counters and pricing notes", saved["q23"].split("\n\n", 1)[-1] if saved else "```\n%s\n```\nPrices ($/MTok in/out/cache-read/5m-write/1h-write): Opus 5.5 4/20/0.20/5/8; Sonnet 5.5 2/10/0.10/2.5/4 (cache read $0.20 in cost_s20); Haiku 5.5 0.10/0.50/0.01/0.125/0.20 up to 100K prompt, 0.50/2.50/0.05/0.625/1.0 above; Fable 5.2 priced as Fable 5.1 10/50/0.25/12.5/20." % json.dumps(dict(st), indent=1, sort_keys=True),
           "Counter dict printed by the script (duplicates, cross-file duplicates, unpriced models, multi-iteration responses).", "")
    O.q("q24", "Compaction overhead: the first request after each compaction rewrites the cache (cache write there vs the seat's average request)",
        "select seat, sum(after_compact), round(avg(case when after_compact=1 then cw5m+cw1h end)), round(avg(cw5m+cw1h)), round(sum(case when after_compact=1 then cost end),2), round(100.0*sum(case when after_compact=1 then cost end)/sum(cost),2), round(sum(case when after_compact=1 then out end)) from req where %s and harness='claude' group by seat having sum(after_compact)>0 order by 5 desc" % W["complete"],
        ["seat", "first-after-compaction reqs", "avg cache write there", "avg cache write, all reqs", "their cost", "% of seat cost", "output tokens there"], WN["complete"], money=("their cost",), pct=("% of seat cost",),
        note="Proxy only: it counts the request after the cut, not the summarising request before it (that is a normal request with a large context and is inside the seat's other cost).")
    O.q("q25", "Cost of each unit's first request (a fresh session writes its whole start-up prefix to cache) vs the unit's total, by seat; units whose first request is inside the window",
        "select seat, count(*), round(avg(ctx)), round(sum(cost),2), round(100.0*sum(cost)/(select sum(cost) from req r2 where r2.seat=req.seat and %s),1), round(avg(cw5m+cw1h)) from req where seq_first=1 and %s and substr(unit_start,1,19)=substr(ts,1,19) group by seat order by 4 desc" % (W["complete"], W["complete"]),
        ["seat", "units", "avg first ctx", "first-request cost", "% of seat cost", "avg cache write on first req"], WN["complete"], money=("first-request cost",), pct=("% of seat cost",))
    O.q("q26", "Units per seat and requests per unit (complete window; a unit = one transcript file)",
        "select seat, count(*), sum(n), round(avg(n),1), round(sum(cost),2), round(sum(cost)/count(*),2) from units where unit_start >= '%s' group by seat order by 5 desc" % CS,
        ["seat", "units started", "requests", "avg req / unit", "cost", "cost / unit"], WN["complete"], money=("cost",))
    O.q("q12d", "Baseline window: share of requests and cost at ctx > 300K (same query as q12c)",
        "select 'baseline', round(sum(case when ctx>300000 then 1 end)*100.0/count(*),1), round(100.0*sum(case when ctx>300000 then cost end)/sum(cost),1), count(distinct case when ctx>300000 then unit end), count(distinct unit), round(sum(case when ctx>300000 then cost end)), round(sum(cost)) from req where %s" % W["baseline-rerun"],
        ["", "% req >300K", "% cost on reqs >300K", "units that reached >300K", "units", "cost >300K", "cost"], WN["baseline-rerun"], pct=("% req >300K", "% cost on reqs >300K"), money=("cost >300K", "cost"))
    O.q("q14c", "Compactions per 1000 requests: baseline window vs complete window after 11-13T07:15:44 (instance-or-brief seat; main + subagents together)",
        "select b.seat_brief, b.c, round(1000.0*b.c/b.n,2), a.c, round(1000.0*a.c/a.n,2) from (select r.seat_brief, count(*) n, (select count(*) from comp c where c.seat_brief=r.seat_brief and %s) c from req r where %s group by r.seat_brief) b join (select r.seat_brief, count(*) n, (select count(*) from comp c where c.seat_brief=r.seat_brief and %s) c from req r where %s group by r.seat_brief) a on a.seat_brief=b.seat_brief where b.seat_brief in ('lead','builder','coordinator','planner','reviewer') order by a.c desc"
        % (W["baseline-rerun"].replace("ts", "c.ts"), W["baseline-rerun"].replace("ts", "r.ts"), "(substr(c.ts,1,19) >= '%s' and substr(c.ts,1,19) <= '%s')" % (NEW_COHORT_START, E), "(substr(r.ts,1,19) >= '%s' and substr(r.ts,1,19) <= '%s')" % (NEW_COHORT_START, E)),
        ["seat (brief)", "baseline compactions", "per 1000 req", "after compactions", "per 1000 req "], "baseline vs 11-13T07:15:44..end")
    O.q("q23b", "Seats' model mix after the instances went live (seats of T3 threads only, requests from units started >= #373)",
        "select seat, model, effort, count(*), round(sum(cost),2) from req where seat in ('lead','builder','planner','reviewer','coordinator') and seat_src in ('instance','thread') and substr(unit_start,1,19) >= '%s' and %s group by 1,2,3 order by 1, 5 desc" % (NEW_COHORT_START, W["7d"]),
        ["seat", "model", "effort", "req", "cost"], "7d, units started after #373", money=("cost",))

    with open(os.path.join(a.out, "tables.md"), "w") as fh:
        fh.write("# spend_map tables (window: %s .. %s UTC)\n\nEvery table has its SQL. Cost = list-rate API equivalent (Sonnet cache read $0.10, Fable 5.2 priced as Fable 5.1).\n\n" % (S, E))
        fh.write("\n".join(O.tables))
    with open(os.path.join(a.out, "queries.md"), "w") as fh:
        fh.write("# queries\n\nCommand: `nice -n 10 python3 -I scripts/spend_map.py --start %sZ --end %sZ --out data` (from the A-spend-map folder). Output: data/requests.jsonl.gz, data/requests.sqlite, data/tables.md, data/summary.json.\n\n"
                 "Definitions: request = deduped assistant message id (baseline rules); ctx = fresh input + cache write + cache read of one forward pass (the largest single `message` iteration if a response has several); "
                 "cost = list-rate API equivalent of the main-thread usage; seat = the T3 thread's seat when the session maps to a T3 thread (its instance, else the lead rule in thread_seats.py, else its first message), else the brief's Seat line (baseline rule); "
                 "seat_brief = the baseline's rule on the brief only; workstream = the nearest lead ancestor's title; kind = rule in KIND_RULES of scripts/spend_map.py (ordered regex on thread title, then seat); "
                 "PST day = ts - 8h; p50/p90 nearest-rank. Tables are SQL on requests.sqlite unless marked Python.\n\n" % (S, E))
        fh.write("\n\n".join(O.queries) + "\n")
    with open(os.path.join(a.out, "summary.json"), "w") as fh:
        json.dump(O.json, fh, indent=1, default=str)

    # ---- print the seat table (evidence of done)
    print("window %sZ .. %sZ; %d Claude Code + Pi(Claude) requests; units %d" % (S, E, len(rows), len(ustat)))
    for qid in ("q03a", "q03b"):
        t = O.json[qid]
        print("\n%s %s [%s]" % (qid, t["title"][:60], t["window"]))
        print("%-26s %8s %10s %10s %10s %8s %10s %7s" % ("seat", "req", "cw5m", "cw1h", "cache read", "avg ctx", "cost $", "share"))
        for r in t["rows"]:
            print("%-26s %8d %10s %10s %10s %8s %10s %6.1f%%" % (r[0][:26], r[1], fnum(r[3]), fnum(r[4]), fnum(r[5]), fnum(r[7]), format(round(r[8]), ","), r[9] or 0))
    print("\nparser proof:", json.dumps(dict(requests=bl[0], published=BASELINE_PUBLISHED["requests"], cache_read=bl[2], cache_write=bl[3], out=bl[4])))
    print("counters:", dict(st or {}))


if __name__ == "__main__":
    main()
