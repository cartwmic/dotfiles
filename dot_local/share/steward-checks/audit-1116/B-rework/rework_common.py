#!/usr/bin/env python3
"""Shared helpers for rework_run.py / rework_analysis.py (rework and waste audit, Claude Code transcripts + T3 + review logs. Read-only on every source; writes only to --out.

    nice -n 10 python3 rework_run.py --start ISO_START --end ISO_END [--out DIR]

Stage 1 (rework_scan.py) reads ~/.claude/projects once into <out>/scan.sqlite (skipped if it exists for this window; --rescan forces it).
Stage 2 (this file) joins that with ~/.t3/userdata/statev2.sqlite and ~/.local/share/agent-traces/emitted/review and
prints one line per category. Every category is measured for the full window and for the complete window (from AUDIT_COMPLETE_FROM; default: the whole window, so the two agree).
Cost = API-equivalent at list rates (Fable 5.2 priced as Fable 5.1).
"""
import argparse
import collections
import datetime as dt
import difflib
import glob
import hashlib
import itertools
import json
import os
import re
import sqlite3
import sys
import urllib.parse

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rework_scan as scan  # noqa: E402

HOME = os.path.expanduser("~")
T3_DB = os.path.join(HOME, ".t3", "userdata", "statev2.sqlite")
REVIEW_ROOT = os.path.join(HOME, ".local", "share", "agent-traces", "emitted", "review")
COMPLETE_FROM = os.environ.get("AUDIT_COMPLETE_FROM") or "0000-01-01T00:00:00"  # the "complete" window starts here; unset, it is the whole window

WINDOWS = ("full", "complete")


def iso19(s):
    return s.replace("Z", "")[:19]


# ---------------------------------------------------------------- query log
class QLog:
    def __init__(self, path):
        self.path = path
        self.f = open(path, "w")
        self.f.write("# Queries: every [q:id] in the report points here\n\n"
                     "Rerun everything: `nice -n 10 python3 rework_run.py --start ISO_START --end ISO_END [--out DIR]`\n"
                     "(stage 1 reads ~/.claude/projects into data/scan.sqlite; add --rescan to redo it).\n\n")

    def add(self, qid, what, out_file, sql=None):
        self.f.write("## q:%s\n- what: %s\n- output: %s\n" % (qid, what, out_file))
        if sql:
            self.f.write("- sql/rule:\n```\n%s\n```\n" % sql.strip())
        self.f.write("\n")
        self.f.flush()


# ---------------------------------------------------------------- T3
def load_t3():
    c = sqlite3.connect("file:%s?mode=ro" % T3_DB, uri=True)
    c.execute("PRAGMA query_only=1")
    th = {}
    for tid, title, ca, pj in c.execute("select thread_id,title,created_at,payload_json from orchestration_v2_projection_threads"):
        p = json.loads(pj)
        lin = p.get("lineage") or {}
        th[tid] = dict(id=tid, title=title or "", instance=p.get("providerInstanceId"), model=(p.get("modelSelection") or {}).get("model"),
                       created=ca, parent=lin.get("parentThreadId"), rel=lin.get("relationshipToParent"), natives=[])
    native = {}
    for tid, pj in c.execute("select thread_id,payload_json from orchestration_v2_projection_provider_threads"):
        p = json.loads(pj)
        nid = (p.get("nativeThreadRef") or {}).get("nativeId")
        if nid and tid in th:
            th[tid]["natives"].append(nid)
            native.setdefault(nid, tid)
    runs = collections.defaultdict(list)
    for rid, tid, status, req, comp, inst, pj in c.execute("select run_id,thread_id,status,requested_at,completed_at,provider_instance_id,payload_json from orchestration_v2_projection_runs"):
        runs[tid].append((req, comp, status, inst))
        if tid in th:
            try:
                mdl = (json.loads(pj).get("modelSelection") or {}).get("model")
            except ValueError:
                mdl = None
            th[tid].setdefault("run_models", []).append((req or "", mdl or ""))
    c.close()
    return th, native, runs


SEAT_RE = re.compile(r"Seat:\s*\**\s*([A-Za-z]+)")


def seat_label(inst, head):
    if inst in ("seat-lead", "seat-builder", "seat-reviewer", "seat-planner"):
        return inst[5:]
    if inst == "coordinator":
        return "coordinator"
    m = SEAT_RE.search(head or "")
    if m:
        w = m.group(1).lower()
        if w in ("lead", "builder", "reviewer", "review", "planner", "plan", "coordinator", "build", "implementation"):
            return {"review": "reviewer", "plan": "planner", "build": "builder", "implementation": "builder"}.get(w, w)
    if inst in ("pi", "pi-lead", "codex"):
        return inst
    return "unseated"


# ---------------------------------------------------------------- command classes
ENVA = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)\s+)+")
def split_cmd(cmd):
    """Split a shell line on && || ; | and newlines outside quotes; text after a heredoc marker is dropped."""
    i = cmd.find("<<")
    if i >= 0:
        cmd = cmd[:i]
    out, cur, q, n, i = [], [], None, len(cmd), 0
    while i < n:
        ch = cmd[i]
        if q:
            cur.append(ch)
            if ch == "\\" and q == '"' and i + 1 < n:
                cur.append(cmd[i + 1])
                i += 1
            elif ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            cur.append(ch)
        elif ch == "\\" and i + 1 < n and cmd[i + 1] == "\n":
            cur.append(" ")
            i += 1
        elif ch in ";\n" or (ch in "&|" and i + 1 < n and cmd[i + 1] == ch) or ch == "|":
            out.append("".join(cur))
            cur = []
            if ch in "&|" and i + 1 < n and cmd[i + 1] == ch:
                i += 1
        else:
            cur.append(ch)
        i += 1
    out.append("".join(cur))
    return out
IGNORE_WORD = {"cd", "echo", "date", "true", "false", "set", "export", "printf", ":", "pwd", "test", "[", "[[", "exit", "wait", "fi", "done", "then", "do", "else", "head", "grep", "jq", "wc", "cut", "sort", "awk", "tee", "tr", "uniq", "sed"}
POLL_TOOLS = {"mcp__t3-code__task_status", "mcp__t3-code__t3_thread_read", "mcp__t3-code__t3_thread_list", "mcp__t3-code__t3_thread_search",
              "mcp__t3-code__list_thread_pull_requests", "TaskOutput", "mcp__t3-code__t3_pending_request", "mcp__t3-code__list_scheduled_tasks",
              "mcp__t3-code__t3_worktree_status", "mcp__t3-code__t3_worktree_list", "mcp__t3-code__t3_queue"}
WAIT_TOOLS = {"mcp__t3-code__t3_thread_wait", "mcp__t3-code__t3_background_wait", "Monitor", "ScheduleWakeup"}
POLL_SEG = [re.compile(p) for p in (
    r"^gh run (view|list)\b", r"^gh pr (checks|view|status|list)\b", r"^ledger (bearings|list|show|asks?)\b", r"^kgate (status|logs|list|tail|show)\b",
    r"^run-and-wake (status|list|show|wait)\b", r"^agent-traces review report\b", r"^task_status\b")]
WAIT_SEG = [re.compile(p) for p in (r"^sleep\b", r"^gh run watch\b", r"^tail (-f|--pid|-F)\b", r"^(until|while)\b", r"^timeout \S+ (tail|gh run watch|sleep)\b", r"^kgate wait\b")]
GATE_SEG = re.compile(r"^(kgate(\s|$)|kgate-flake-repeat(\s|$)|heavy-gate(\s|$)|[\w.-]*journey[\w.-]*\.(sh|py|ts|mjs)(\s|$)|journeys?(\s|$)|gh run rerun(\s|$)|gh workflow run(\s|$)|run-and-wake(\s|$).*\bkgate(\s|$))")


def first_cmd(seg):
    seg = seg.strip()
    seg = ENVA.sub("", seg)
    changed = True
    while changed:
        changed = False
        for pre in ("nice -n 10 ", "nice ", "time ", "sudo ", "command ", "exec "):
            if seg.startswith(pre):
                seg = seg[len(pre):].lstrip()
                changed = True
        m = re.match(r"^timeout \S+\s+", seg)
        if m and not re.match(r"^timeout \S+ (tail|gh run watch|sleep)\b", seg):
            seg = seg[m.end():]
            changed = True
    w = seg.split(None, 1)
    if w:
        base = os.path.basename(w[0])
        seg = base + (" " + w[1] if len(w) > 1 else "")
    return seg


def classify_call(tool, key):
    """-> (cls, gate_text|None). cls in poll, wait, other."""
    if tool in POLL_TOOLS:
        return "poll", None
    if tool in WAIT_TOOLS:
        return "wait", None
    if tool != "Bash":
        return "other", None
    segs = [first_cmd(s) for s in split_cmd(key or "")]
    segs = [s for s in segs if s and s.split(None, 1)[0] not in IGNORE_WORD and not s.startswith(("2>", ">", "&", "|", "#"))]
    if not segs:
        return "other", None
    gate = None
    n_poll = n_wait = 0
    for s in segs:
        if any(p.search(s) for p in WAIT_SEG):
            n_wait += 1
        elif any(p.search(s) for p in POLL_SEG):
            n_poll += 1
        elif gate is None and GATE_SEG.search(s) and not re.match(r"^kgate (cancel|status|logs|list|tail|show|wait|--help|help)\b", s):
            gate = s
    if gate is None and n_poll + n_wait == len(segs):
        return ("wait" if n_wait else "poll"), None
    return "other", gate


HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
NUM = re.compile(r"\d+")


def norm_gate(g):
    g = HEX.sub("H", g)
    g = NUM.sub("N", g)
    return re.sub(r"\s+", " ", g)[:200]


def strict_gate(g):
    return re.sub(r"\s+", " ", g)[:200]




EXPLICIT_RE = re.compile(r"^(kgate-flake-repeat(\.sh)?|gh run rerun)(\s|$)")


def explicit_rerun(key):
    """A command segment that is itself a flake repeat or a CI rerun (not a mention of one in cat/grep/git)."""
    for s in split_cmd(key or ""):
        s = first_cmd(s)
        if EXPLICIT_RE.match(s):
            return s.split(None, 2)[0] if not s.startswith("gh") else "gh run rerun"
    return None
