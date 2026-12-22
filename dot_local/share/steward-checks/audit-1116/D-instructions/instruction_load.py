#!/usr/bin/env python3
"""What fixed context (instructions, rules, tool lists) costs per session and per week.

Read-only. Stdlib only. One pass over each transcript file.

    nice -n 10 python3 instruction_load.py --start ISO_START --end ISO_END [--out DIR]   (--out defaults to $AUDIT_OUT/instructions)

Windows reported side by side: "full" = [start, end]; "complete" = [max(start, AUDIT_COMPLETE_FROM), end]
(AUDIT_COMPLETE_FROM unset: the two windows agree).

Method
  first request  = input + cache_creation + cache_read tokens of a session's first assistant record
                   (deduped by message.id, largest output_tokens). Includes system prompt, built-in tool
                   schemas, injected attachments and the first user message.
  parts          = the pre-first-request attachments Claude Code writes into the transcript (hook context,
                   CLAUDE.md/MEMORY.md, system prompt, deferred tool list, agent list, MCP notes, skill
                   list) plus the first user message. Measured in chars, converted at chars/4.
                   Built-in tool schemas are not in the transcript: they sit in the residual.
  weekly cost    = per request, the fixed part's tokens are either read from cache (cache_read rate) or
                   rewritten (cache_write rate) in proportion to how much of the fixed prefix the request's
                   cache_read covered: cov = min(1, cache_read / fixed_tokens). Priced at list rates.
Outputs (in --out): sessions.jsonl, summary.json, first_request.csv, parts.csv, weekly_cost.csv, rules.json,
                    briefs/, reads.json, traces.json.
"""
import argparse, csv, datetime as dt, json, os, re, sqlite3, statistics, subprocess, sys
from collections import Counter, defaultdict

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lead_rule import Seats  # noqa: E402

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
PI_ROOT = os.path.join(HOME, ".pi", "agent", "sessions")
T3_DB = os.path.join(HOME, ".t3", "userdata", "statev2.sqlite")
COMPLETE_FROM = os.environ.get("AUDIT_COMPLETE_FROM") or "0000-01-01T00:00:00"


def _rate(i, o, cr=None):
    return (i, o, cr if cr is not None else i * 0.1, i * 1.25, i * 2.0)


RATES = {
    "claude-opus-5-5": _rate(4, 20, 0.20), "claude-opus-5": _rate(5, 25), "claude-opus-4-8": _rate(5, 25),
    "claude-opus-4-7": _rate(5, 25), "claude-opus-4-6": _rate(5, 25),
    "claude-sonnet-5-5": _rate(2, 10, 0.20), "claude-sonnet-5": _rate(2, 10), "claude-sonnet-4-6": _rate(3, 15),
    "claude-fable-5-1": _rate(10, 50, 0.25), "claude-mythos-5-1": _rate(10, 50, 0.25), "claude-fable-5": _rate(10, 50),
    "claude-haiku-4-5": _rate(1, 5),
}
ASSUMED = {"claude-fable-5-2": "claude-fable-5-1"}  # no price card: priced as Fable 5.1
H55S, H55L = _rate(0.10, 0.50), _rate(0.50, 2.50)


def rate_for(model, prompt_tokens):
    if model.startswith("claude-haiku-5-5"):
        return H55L if prompt_tokens > 100_000 else H55S
    for k in [model] + [m for m in list(RATES) + list(ASSUMED) if model.startswith(m + "-20") or model.startswith(m + "[")]:
        if k in ASSUMED:
            k = ASSUMED[k]
        if k in RATES:
            return RATES[k]
    return None


def usage_tuple(u):
    cc = u.get("cache_creation") or {}
    cw5, cw1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if cw5 is None and cw1 is None:
        cw5, cw1 = u.get("cache_creation_input_tokens") or 0, 0
    return (u.get("input_tokens") or 0, u.get("output_tokens") or 0, cw5 or 0, cw1 or 0, u.get("cache_read_input_tokens") or 0)


def size(x):
    if x is None:
        return 0
    if isinstance(x, str):
        return len(x)
    if isinstance(x, list):
        return sum(size(i) + 1 for i in x)
    if isinstance(x, dict):
        return len(json.dumps(x))
    return len(str(x))


def text_of(ct):
    if isinstance(ct, str):
        return ct
    if isinstance(ct, list):
        return "\n".join(b.get("text", "") for b in ct if isinstance(b, dict) and b.get("type") == "text")
    return ""


def is_tool_result_only(ct):
    return isinstance(ct, list) and ct and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in ct)


# ---------------------------------------------------------------- T3
class T3:
    def __init__(self):
        c = sqlite3.connect("file:%s?mode=ro" % T3_DB, uri=True)
        c.execute("PRAGMA query_only=1")
        self.th = {}
        for tid, title, pj in c.execute("select thread_id,title,payload_json from orchestration_v2_projection_threads"):
            p = json.loads(pj)
            self.th[tid] = dict(title=title or "", instance=p.get("providerInstanceId"))
        self.native = {}
        for tid, pj in c.execute("select thread_id,payload_json from orchestration_v2_projection_provider_threads"):
            p = json.loads(pj)
            nid = (p.get("nativeThreadRef") or {}).get("nativeId")
            if nid and tid in self.th:
                self.native.setdefault(nid, (tid, p.get("providerInstanceId")))
        self.seats = Seats(c)

    def seat(self, sid):
        """(seat label, thread id, title)"""
        h = self.native.get(sid)
        if not h:
            return None
        return thread_label(self.seats.seat_of(*h), h[1] or self.th[h[0]]["instance"]), h[0], self.th[h[0]]["title"]


def thread_label(seat, instance):
    """The seat in the old instance spelling (seat-lead), whatever instance the thread runs on; a thread with no seat is listed under its instance."""
    return instance if not seat else seat if seat == "coordinator" else "seat-" + seat


# ---------------------------------------------------------------- Claude Code scan
WATCH = {"design-principles.md": "design-principles", "reviewer-brief.md": "reviewer-brief", "findings-contract.md": "findings-contract",
         "COMMON.md": "COMMON.md", "reviewer-examples.md": "reviewer-examples", "finding-triage.md": "finding-triage",
         "agent-harness/README.md": "agent-harness-README"}
PLAYBOOK_HEAD = re.compile(r"# Playbook rules for your position \(([^)]*)\)")
RULE_ID = re.compile(r"(?m)^([0-9a-f]{8}): ")
POS_HEAD = re.compile(r"# Your position: (\S+)")
TRACE_RES = {
    "ledger_decide": re.compile(r"\bledger['\"]?\s+decide\b|pane-bin/ledger['\"]?\s+decide\b"),
    "ledger_open": re.compile(r"ledger['\"]?\s+open\b"),
    "ledger_publish_plan": re.compile(r"publish-plan"),
    "agent_traces_review_add": re.compile(r"agent-traces\s+review\s+add"),
    "agent_traces_review_normalize": re.compile(r"agent-traces\s+review\s+normalize"),
    "agent_traces_review_label": re.compile(r"agent-traces\s+review\s+label"),
    "kgate": re.compile(r"\bkgate\b"),
    "heavy_gate": re.compile(r"heavy-gate"),
    "kgate_flake_repeat": re.compile(r"kgate-flake-repeat"),
    "gh_pr_create": re.compile(r"gh\s+pr\s+create"),
    "gh_run_watch": re.compile(r"gh\s+run\s+watch"),
    "sleep_poll": re.compile(r"(?:^|[;&|]\s*)sleep\s+\d+"),
}
DECISIONS_LINE = re.compile(r"Decisions:\s*(#\d+|none material)")


def scan(start_s, end_s, floor_ts, t3, st):
    units = {}
    for dp, dn, fn in os.walk(PROJECTS):
        dn.sort()
        for f in sorted(fn):
            if not f.endswith(".jsonl"):
                continue
            path = os.path.join(dp, f)
            try:
                if os.path.getmtime(path) < floor_ts:
                    st["files_skipped_mtime"] += 1
                    continue
            except OSError:
                continue
            rel = os.path.relpath(path, PROJECTS).split(os.sep)
            is_sub = "subagents" in rel
            u = scan_file(path, rel, is_sub, start_s, end_s, t3, st)
            if u:
                units[u["unit"]] = u
    return units


def scan_file(path, rel, is_sub, start_s, end_s, t3, st):
    st["files_scanned"] += 1
    session = rel[1] if is_sub else rel[-1][:-6]
    unit = ("sub:%s/%s" % (rel[1], rel[-1][:-6])) if is_sub else rel[-1][:-6]
    pre = defaultdict(int)          # attachment type -> chars, before first assistant
    pre_n = Counter()
    hook_text = ""
    first_user = None
    first_ts = None
    first_usage = None
    first_model = None
    cwd = entry = None
    reqs = {}                       # message id -> (ts, model, usage_tuple, output)
    order = []
    late_att = Counter()
    hooknames = Counter()
    reads = []                      # (watch label, idx of assistant msgs so far, tool_use_id)
    pending_reads = {}
    traces = Counter()
    decisions_lines = 0
    delegate = Counter()
    seen_first_asst = False
    seen_tu = set()
    late_hook_chars = Counter()
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                st["bad_lines"] += 1
                continue
            t = r.get("type")
            cwd = cwd or r.get("cwd")
            entry = entry or r.get("entrypoint")
            if t == "attachment":
                a = r.get("attachment") or {}
                at = a.get("type")
                if at in ("hook_success", "hook_additional_context", "hook_non_blocking_error", "hook_blocking_error"):
                    hooknames[(at, a.get("hookName") or a.get("hookEvent") or "?", "late" if seen_first_asst else "pre")] += 1
                if seen_first_asst:
                    late_att[at] += 1
                    if at == "hook_additional_context":
                        c = a.get("content")
                        late_hook_chars[a.get("hookName") or "?"] += size(c)
                    continue
                pre_n[at] += 1
                if at == "hook_additional_context":
                    c = a.get("content")
                    s = "\n".join(c) if isinstance(c, list) else str(c)
                    hook_text += s + "\n"
                    pre["hook_context"] += len(s)
                elif at == "hook_success":
                    pre["hook_success_stdout(not counted)"] += size(a.get("stdout"))
                elif at == "instructions":
                    for fl in a.get("files") or []:
                        p = fl.get("path", "")
                        k = "instr:CLAUDE.md-user" if p.endswith("/.claude/CLAUDE.md") else "instr:MEMORY.md" if p.endswith("MEMORY.md") else "instr:other(%s)" % os.path.basename(p)
                        pre[k] += size(fl.get("content"))
                elif at == "prompt_snapshot":
                    pre["system_prompt"] += size(a.get("systemPrompt"))
                elif at == "deferred_tools_delta":
                    pre["deferred_tool_list"] += size(a.get("addedLines"))
                elif at == "agent_listing_delta":
                    pre["agent_list"] += size(a.get("addedLines"))
                elif at == "mcp_instructions_delta":
                    pre["mcp_instructions"] += size(a.get("addedBlocks"))
                elif at == "skill_listing":
                    pre["skill_list"] += size(a.get("content"))
                elif at in ("environment", "model", "advisor_tool", "date", "remote_session_change", "session_context"):
                    pre["misc_attachments"] += size(a)
                else:
                    pre["other:" + str(at)] += size(a)
                continue
            if t == "user":
                m = r.get("message") or {}
                ct = m.get("content")
                if is_tool_result_only(ct):
                    for b in ct:
                        tid = b.get("tool_use_id")
                        if tid in pending_reads:
                            lab, idx = pending_reads.pop(tid)
                            reads.append((lab, idx, size(b.get("content"))))
                    continue
                if first_user is None and not r.get("isMeta"):
                    tx = text_of(ct)
                    if not (tx.startswith("<command-name>") or tx.startswith("<local-command")):
                        first_user = tx
                continue
            if t != "assistant":
                continue
            m = r.get("message") or {}
            ts = r.get("timestamp")
            u = m.get("usage")
            model = m.get("model") or "unknown"
            if not ts or not u or model == "<synthetic>":
                continue
            key = m.get("id") or r.get("requestId") or r.get("uuid")
            tup = usage_tuple(u)
            old = reqs.get(key)
            if old is None:
                order.append(key)
                reqs[key] = (ts, model, tup)
            elif tup[1] > old[2][1]:
                reqs[key] = (old[0], model, tup)
            if first_ts is None:
                first_ts, first_model = ts, model
                first_usage = tup
                seen_first_asst = True
            # tool uses
            ct = m.get("content")
            if isinstance(ct, list):
                for b in ct:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    if b.get("id") in seen_tu:
                        continue
                    seen_tu.add(b.get("id"))
                    nm, inp = b.get("name") or "", b.get("input") or {}
                    if nm == "Read":
                        fp = str(inp.get("file_path", ""))
                        for k, lab in WATCH.items():
                            if fp.endswith(k) and "audit-1116" not in fp:
                                pending_reads[b.get("id")] = (lab, len(order))
                    if nm == "Bash":
                        cmd = str(inp.get("command", ""))
                        for tk, rx in TRACE_RES.items():
                            if rx.search(cmd):
                                traces[tk] += 1
                        if "Decisions:" in cmd and "gh pr" in cmd:
                            traces["gh_pr_body_has_Decisions_line"] += 1
                    if nm.endswith("delegate_task") or nm.endswith("t3_thread_launch"):
                        s = json.dumps(inp)
                        delegate["calls"] += 1
                        if "seat-" in s:
                            delegate["with_seat_instance"] += 1
                        if "providerInstanceId" in s or "instanceId" in s:
                            delegate["with_instance_field"] += 1
                    if nm.endswith("update_artifact") or nm.endswith("create_artifact"):
                        traces["shartifacts_write"] += 1
                    if nm.endswith("schedule_task"):
                        traces["schedule_task"] += 1
                    if nm in ("Agent", "Task"):
                        traces["Agent_tool"] += 1
                for b in ct:
                    if isinstance(b, dict) and b.get("type") == "text" and DECISIONS_LINE.search(b.get("text", "")):
                        decisions_lines += 1
    if first_ts is None:
        return None
    thr = t3.seat(session)
    return dict(unit=unit, session=session, is_sub=is_sub, path="/".join(rel), cwd=cwd, entrypoint=entry,
                seat=thr[0] if thr else None, thread=thr[1] if thr else None, title=(thr[2] if thr else "")[:80],
                first_ts=first_ts, first_model=first_model, first_usage=first_usage, pre=dict(pre), pre_n=dict(pre_n),
                first_user=first_user or "", hook_text=hook_text, reqs=[(reqs[k][0], reqs[k][1], reqs[k][2]) for k in order],
                late_att=dict(late_att), late_hook_chars=dict(late_hook_chars), hooknames={"|".join(k): v for k, v in hooknames.items()}, reads=reads,
                traces=dict(traces), decisions_lines=decisions_lines, delegate=dict(delegate))


# ---------------------------------------------------------------- Pi scan
def scan_pi(start_s, end_s, floor_ts, t3, st):
    out = []
    for dp, dn, fn in os.walk(PI_ROOT):
        for f in sorted(fn):
            if not f.endswith(".jsonl"):
                continue
            path = os.path.join(dp, f)
            if os.path.getmtime(path) < floor_ts:
                continue
            st["pi_files_scanned"] += 1
            sid = None
            sysn = usern = 0
            cm = Counter()
            first = None
            reqs = []
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    ty = r.get("type")
                    if ty == "session":
                        sid = r.get("id")
                    if ty == "custom_message" and first is None:
                        cm[r.get("customType")] += size(r.get("content"))
                    if ty != "message":
                        continue
                    m = r.get("message") or {}
                    role = m.get("role")
                    if role == "system" and first is None:
                        sysn += size(m.get("content"))
                    elif role == "user" and first is None:
                        usern += size(m.get("content"))
                    elif role == "assistant" and m.get("usage"):
                        u = m["usage"]
                        c = u.get("cost") or {}
                        tup = (u.get("input", 0), u.get("output", 0), u.get("cacheWrite", 0), u.get("cacheRead", 0), c.get("total", 0.0), c.get("cacheRead", 0.0), c.get("cacheWrite", 0.0))
                        ts = r.get("timestamp") or m.get("timestamp")
                        if isinstance(ts, (int, float)):
                            ts = dt.datetime.fromtimestamp(ts / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                        reqs.append((str(ts), m.get("model"), tup))
                        if first is None:
                            first = tup
            if first is None:
                continue
            thr = t3.seat(sid) if sid else None
            out.append(dict(path=f, session=sid, seat=(thr[0] if thr else None), first_ts=reqs[0][0], first=first,
                            sys_chars=sysn, user_chars=usern, custom=dict(cm), reqs=reqs))
    return out


# ---------------------------------------------------------------- analysis helpers
def pct(vals, p):
    if not vals:
        return 0
    v = sorted(vals)
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def seat_label(u):
    if u["is_sub"]:
        return "subagent"
    if u["seat"]:
        return u["seat"]
    cw = u.get("cwd") or ""
    if cw.startswith(("/Users/", "/Volumes/")):
        return "no-thread (mac path)"
    return "no-thread (%s)" % (u["entrypoint"] or "?")


def first_total(u):
    i, o, w5, w1, cr = u["first_usage"]
    return i + w5 + w1 + cr


PART_ORDER = ["system_prompt", "instr:CLAUDE.md-user", "instr:MEMORY.md", "hook_context", "skill_list", "deferred_tool_list",
              "agent_list", "mcp_instructions", "misc_attachments", "first_user"]


def parts_of(u):
    p = defaultdict(int)
    for k, v in u["pre"].items():
        if k.startswith("hook_success"):
            continue
        p[k] += v
    p["first_user"] = len(u["first_user"])
    return p


def req_rate(model, tup):
    """(cr_rate, cw_rate) per Mtok for a request, or None."""
    pt = tup[0] + tup[2] + tup[3] + tup[4]
    r = rate_for(model, pt)
    if r is None:
        return None
    return r[2], (r[4] if tup[3] >= tup[2] else r[3])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", default=os.path.join(os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116"), "instructions"))
    a = ap.parse_args()
    P = lambda s: dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    start, end = P(a.start), P(a.end)
    start_s, end_s = start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")
    comp_s = max(start_s, COMPLETE_FROM)
    wins = {"full": (start_s, end_s), "complete": (comp_s, end_s)}
    st = Counter()
    os.makedirs(a.out, exist_ok=True)
    t3 = T3()
    units = scan(start_s, end_s, start.timestamp(), t3, st)
    pis = scan_pi(start_s, end_s, start.timestamp(), t3, st)
    inwin = lambda ts, w: wins[w][0] <= ts[:19] <= wins[w][1]

    # ---- sessions.jsonl (no big texts)
    with open(os.path.join(a.out, "sessions.jsonl"), "w") as fh:
        for u in units.values():
            d = {k: v for k, v in u.items() if k not in ("first_user", "hook_text", "reqs")}
            d["first_user_chars"] = len(u["first_user"])
            d["hook_chars"] = len(u["hook_text"])
            d["requests"] = len(u["reqs"])
            mp = PLAYBOOK_HEAD.search(u["hook_text"])
            d["position"] = mp.group(1) if mp else ("none" if not u["hook_text"] else "other")
            d["rule_ids"] = RULE_ID.findall(u["hook_text"])
            d["day"] = u["first_ts"][:10]
            d["seat_label"] = seat_label(u)
            fh.write(json.dumps(d, sort_keys=True) + "\n")

    # ---- first-request table, per seat, per window
    rows = []
    for w in wins:
        groups = defaultdict(list)
        for u in units.values():
            if inwin(u["first_ts"], w):
                groups[seat_label(u)].append(u)
        for seat, us in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            tot = [first_total(u) for u in us]
            cr = [u["first_usage"][4] for u in us]
            rows.append(dict(window=w, seat=seat, sessions=len(us), median=pct(tot, 50), p10=pct(tot, 10), p90=pct(tot, 90),
                             min=min(tot), max=max(tot), median_cache_read=pct(cr, 50), median_requests=pct([len(u["reqs"]) for u in us], 50),
                             median_hook_tok=pct([len(u["hook_text"]) / 4 for u in us], 50),
                             median_brief_tok=pct([len(u["first_user"]) / 4 for u in us], 50)))
    for w in wins:
        groups = defaultdict(list)
        for pr in pis:
            if inwin(pr["first_ts"], w):
                groups["pi:" + (pr["seat"] or "no-thread")].append(pr)
        for seat, ps in groups.items():
            tot = [p["first"][0] + p["first"][2] + p["first"][3] for p in ps]
            rows.append(dict(window=w, seat=seat, sessions=len(ps), median=pct(tot, 50), p10=pct(tot, 10), p90=pct(tot, 90), min=min(tot), max=max(tot),
                             median_cache_read=pct([p["first"][3] for p in ps], 50), median_requests=pct([len(p["reqs"]) for p in ps], 50),
                             median_hook_tok=pct([p["sys_chars"] / 4 for p in ps], 50), median_brief_tok=pct([p["user_chars"] / 4 for p in ps], 50)))
    with open(os.path.join(a.out, "first_request.csv"), "w", newline="") as fh:
        w_ = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w_.writeheader()
        w_.writerows(rows)

    # ---- parts per seat (median tokens at chars/4), both windows
    prow = []
    for w in wins:
        groups = defaultdict(list)
        for u in units.values():
            if inwin(u["first_ts"], w):
                groups[seat_label(u)].append(u)
        for seat, us in groups.items():
            pl = [parts_of(u) for u in us]
            names = sorted({k for p in pl for k in p})
            d = dict(window=w, seat=seat, sessions=len(us))
            for n in names:
                d["tok:" + n] = round(pct([p.get(n, 0) / 4 for p in pl], 50))
            known = sum(d["tok:" + n] for n in names)
            d["measured_sum_tok"] = known
            d["median_first_request_tok"] = round(pct([first_total(u) for u in us], 50))
            d["residual_tok(tools schemas+unmeasured)"] = d["median_first_request_tok"] - known
            prow.append(d)
    keys = sorted({k for d in prow for k in d}, key=lambda k: (not k in ("window", "seat", "sessions"), k))
    with open(os.path.join(a.out, "parts.csv"), "w", newline="") as fh:
        w_ = csv.DictWriter(fh, fieldnames=keys)
        w_.writeheader()
        w_.writerows(prow)

    # ---- weekly cost of each fixed part (per window, per seat)
    wc = defaultdict(lambda: defaultdict(float))     # (window, seat) -> field -> value
    sanity = defaultdict(lambda: [0.0, 0.0])         # (window, seat) -> [fixed cost, cache-read+write spend]
    for w in wins:
        for u in units.values():
            seat = seat_label(u)
            p = parts_of(u)
            fixed_tok = sum(v for k, v in p.items() if k != "first_user") / 4 + 0.0
            # fixed prefix = everything measured except the first user message
            # (system_prompt included; built-in tool schemas are not measurable and not priced here)
            for i, (ts, model, tup) in enumerate(u["reqs"]):
                if not inwin(ts, w):
                    continue
                rt = req_rate(model, tup)
                if rt is None:
                    st["unpriced_requests"] += 1
                    continue
                cr_r, cw_r = rt
                cov = min(1.0, tup[4] / fixed_tok) if fixed_tok else 1.0
                blended = cov * cr_r + (1 - cov) * cw_r     # $/Mtok
                key = (w, seat)
                wc[key]["requests"] += 1
                wc[key]["blended_rate_sum"] += blended
                wc[key]["rewrite_requests"] += cov < 0.5
                for k, v in p.items():
                    if k == "first_user":
                        continue
                    wc[key]["$" + k] += (v / 4) * blended / 1e6
                    wc[key]["tok_x_req:" + k] += (v / 4)
                wc[key]["fixed_total_$"] += fixed_tok * blended / 1e6
                # actual cache spend (cache read + write) for the sanity line
                pt = tup[0] + tup[2] + tup[3] + tup[4]
                r = rate_for(model, pt)
                actual = (tup[4] * r[2] + tup[2] * r[3] + tup[3] * r[4]) / 1e6
                wc[key]["actual_cache_$"] += actual
                wc[key]["actual_total_$"] += actual + (tup[0] * r[0] + tup[1] * r[1]) / 1e6
    wcols = sorted({k for v in wc.values() for k in v})
    with open(os.path.join(a.out, "weekly_cost.csv"), "w", newline="") as fh:
        w_ = csv.writer(fh)
        w_.writerow(["window", "seat"] + wcols)
        for (w, seat), d in sorted(wc.items(), key=lambda kv: (kv[0][0], -kv[1]["actual_total_$"])):
            w_.writerow([w, seat] + [round(d.get(c, 0), 4) for c in wcols])

    # ---- playbook rules delivered (as measured from hook context)
    pos = defaultdict(lambda: dict(sessions=0, rule_counts=[], rule_chars=[], hook_chars=[], ids=Counter()))
    rule_text = {}
    unknown = Counter()
    for u in units.values():
        if u["is_sub"] or not inwin(u["first_ts"], "full"):
            continue
        ht = u["hook_text"]
        m = PLAYBOOK_HEAD.search(ht)
        position = m.group(1) if m else ("none" if not ht else "other")
        seat = seat_label(u)
        unknown[(seat, position)] += 1
        ids = RULE_ID.findall(ht)
        d = pos[position]
        d["sessions"] += 1
        d["rule_counts"].append(len(ids))
        d["hook_chars"].append(len(ht))
        d["ids"].update(set(ids))
        # rule texts
        parts = re.split(r"(?m)^(?=[0-9a-f]{8}: )", ht)
        for pr_ in parts:
            mm = re.match(r"([0-9a-f]{8}): ", pr_)
            if mm:
                rule_text.setdefault(mm.group(1), pr_.strip())
    rules_out = dict(
        by_position={k: dict(sessions=v["sessions"], median_rules=pct(v["rule_counts"], 50), max_rules=max(v["rule_counts"] or [0]),
                             median_hook_chars=pct(v["hook_chars"], 50), top_ids=v["ids"].most_common(60)) for k, v in pos.items()},
        seat_by_position={"%s|%s" % k: v for k, v in unknown.items()},
        rule_chars={k: len(v) for k, v in rule_text.items()})
    json.dump(rules_out, open(os.path.join(a.out, "rules.json"), "w"), indent=1, sort_keys=True, default=str)

    # ---- mid-session reads of fixed docs
    reads = defaultdict(lambda: dict(reads=0, chars=0, sessions=set(), requests_after=0))
    for u in units.values():
        if not inwin(u["first_ts"], "full"):
            continue
        n = len(u["reqs"])
        for lab, idx, sz in u["reads"]:
            d = reads[(seat_label(u), lab)]
            d["reads"] += 1
            d["chars"] += sz
            d["sessions"].add(u["unit"])
            d["requests_after"] += max(0, n - idx)
    json.dump({"%s|%s" % k: dict(reads=v["reads"], tokens_chars4=v["chars"] / 4, sessions=len(v["sessions"]), requests_after=v["requests_after"]) for k, v in reads.items()},
              open(os.path.join(a.out, "reads.json"), "w"), indent=1, sort_keys=True)

    # ---- compliance traces by seat
    tr = defaultdict(Counter)
    for u in units.values():
        if u["is_sub"] or not inwin(u["first_ts"], "full"):
            continue
        s = seat_label(u)
        tr[s]["sessions"] += 1
        tr[s].update(u["traces"])
        tr[s]["decisions_lines_in_assistant_text"] += u["decisions_lines"]
        tr[s].update({"delegate_" + k: v for k, v in u["delegate"].items()})
    json.dump({k: dict(v) for k, v in tr.items()}, open(os.path.join(a.out, "traces.json"), "w"), indent=1, sort_keys=True)

    # ---- briefs: first user messages of seat sessions, 20 drawn deterministically (sorted by unit id, every k-th)
    bd = os.path.join(a.out, "briefs")
    os.makedirs(bd, exist_ok=True)
    seatu = sorted([u for u in units.values() if not u["is_sub"] and u["seat"] in ("seat-builder", "seat-lead", "seat-planner", "seat-reviewer")
                    and inwin(u["first_ts"], "full") and len(u["first_user"]) > 800], key=lambda u: u["unit"])
    k = max(1, len(seatu) // 20)
    sample = seatu[::k][:20]
    bi = []
    for u in sample:
        open(os.path.join(bd, u["unit"] + ".txt"), "w").write(u["first_user"])
        bi.append(dict(unit=u["unit"], seat=u["seat"], chars=len(u["first_user"]), title=u["title"]))
    json.dump(dict(population=len(seatu), step=k, sample=bi), open(os.path.join(a.out, "briefs_sample.json"), "w"), indent=1)
    # whole-population brief size per seat
    bsz = defaultdict(list)
    for u in seatu:
        bsz[u["seat"]].append(len(u["first_user"]) / 4)
    json.dump({s: dict(n=len(v), median_tok=pct(v, 50), p90_tok=pct(v, 90)) for s, v in bsz.items()}, open(os.path.join(a.out, "brief_sizes.json"), "w"), indent=1)

    # ---- disk sizes of fixed files (chars/4)
    disk = {}
    for p_ in ["~/.claude/CLAUDE.md", "~/.claude/fleet/seat-coordinator.json", "~/.claude/fleet/seat-lead.json", "~/.claude/fleet/seat-builder.json",
               "~/.claude/fleet/seat-planner.json", "~/.claude/fleet/seat-reviewer.json", "~/.claude/fleet/mcp.json", "~/.claude/settings.json",
               "~/.local/share/agent-harness/design-principles.md", "~/.local/share/agent-harness/reviewer-brief.md",
               "~/.local/share/agent-harness/findings-contract.md", "~/.local/share/agent-harness/finding-triage.md",
               "~/.local/share/agent-harness/reviewer-examples.md", "~/.local/share/agent-harness/README.md",
               "~/.pi/agent/AGENTS.md", "~/.pi/agent/APPEND_SYSTEM.md"]:
        fp = os.path.expanduser(p_)
        if os.path.exists(fp):
            disk[p_] = dict(chars=os.path.getsize(fp), tok=os.path.getsize(fp) // 4)
    sk = os.path.join(HOME, ".claude/skills")
    sks = {}
    for n in sorted(os.listdir(sk) if os.path.isdir(sk) else []):
        f_ = os.path.join(sk, n, "SKILL.md")
        if os.path.exists(f_):
            sks[n] = os.path.getsize(f_)
    disk["skills_SKILL.md_total"] = dict(chars=sum(sks.values()), tok=sum(sks.values()) // 4, n=len(sks))
    json.dump(dict(files=disk, skill_sizes=sks), open(os.path.join(a.out, "disk_sizes.json"), "w"), indent=1)

    # ---- hook names / late attachments (compaction, resume)
    hn, la = Counter(), Counter()
    for u in units.values():
        for k_, v in u["hooknames"].items():
            hn[k_] += v
        for k_, v in u["late_att"].items():
            la[k_] += v
    json.dump(dict(hooknames=dict(hn), late_attachments=dict(la)), open(os.path.join(a.out, "hooks_and_late_attachments.json"), "w"), indent=1)

    # ---- summary
    json.dump(dict(window=[start_s, end_s], complete_from=comp_s, stats=dict(st), units=len(units), pi_sessions=len(pis)), open(os.path.join(a.out, "summary.json"), "w"), indent=1)

    # ---- print
    print("window full %s..%s ; complete from %s  (tokens: usage fields; parts at chars/4)" % (start_s, end_s, comp_s))
    hdr = "%-9s %-26s %5s %8s %8s %8s %8s %8s %6s %7s %7s"
    print(hdr % ("window", "seat", "sess", "median", "p10", "p90", "min", "max", "mreq", "hook_t", "brief_t"))
    for r in rows:
        print(hdr % (r["window"], r["seat"][:26], r["sessions"], int(r["median"]), int(r["p10"]), int(r["p90"]), r["min"], r["max"], int(r["median_requests"]),
                     int(r["median_hook_tok"]), int(r["median_brief_tok"])))
    print("stats:", json.dumps(dict(st)))


if __name__ == "__main__":
    main()
