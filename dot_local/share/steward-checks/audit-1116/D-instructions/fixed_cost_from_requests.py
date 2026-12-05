#!/usr/bin/env python3
"""Weekly cost of each fixed-context part, from A-spend-map's request list joined to this folder's per-session parts.

    nice -n 10 python3 fixed_cost_from_requests.py [--requests FILE] [--start ISO --end ISO] [--out DIR]
    (--requests defaults to $AUDIT_OUT/spend-map/requests.jsonl.gz; --out to $AUDIT_OUT/instructions, where instruction_load.py wrote sessions.jsonl)

For each request A recorded (cr = cache read, cw5m/cw1h = cache write tokens, inp = fresh input), the prompt is laid out as
  [residual: built-in tool schemas + base system prompt, inferred] [system_prompt] [CLAUDE.md] [MEMORY.md] [repo AGENTS.md] [hook context]
  [skill list] [deferred tool list] [agent list] [mcp notes] [other attachments] [first user message] [rest of conversation]
and the first `cr` tokens are priced as cache read, the next `cw5m+cw1h` as cache write (1h/5m in A's proportion), the next `inp` as fresh input.
A part's cost is the price of the tokens of that interval, so a first request or a request right after compaction pays the write price
and a later request pays the read price, with no assumption about how often rewrites happen.
Order inside the prefix is an assumption (the transcript does not show it); it only moves cost between neighbouring parts.
residual per session = first request total - measured parts (chars/4). Part tokens = chars/4 (approximation).
Rates: A-spend-map primary basis ($/Mtok in,cache read,write5m,write1h): opus-5-5 4,0.20,5,8; sonnet-5-5 2,0.10,2.5,4; haiku-5-5 0.10/0.01/0.125/0.20 (<=100K ctx)
and 0.50/0.05/0.625/1.0 (>100K); fable-5-2 priced as fable-5-1 10,0.25,12.5,20. 's20' = Sonnet cache read at 0.20 instead of 0.10.
Also prices: re-injection of SessionStart context/CLAUDE.md/skill list after compact or resume (write only, carry not priced = lower bound).
"""
import argparse, collections, csv, datetime as dt, gzip, json, os

def _window(a):
    """--start/--end if given; else the window instruction_load.py wrote into <out>/summary.json; else the 7 days ending now."""
    if a.start and a.end:
        return a.start.replace("Z", "")[:19], a.end.replace("Z", "")[:19]
    try:
        w = json.load(open(os.path.join(a.out, "summary.json")))["window"]
        return w[0][:19], w[1][:19]
    except (OSError, ValueError, KeyError):
        end = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, microsecond=0)
        return (end - dt.timedelta(days=7)).isoformat(), end.isoformat()
_ROOT = os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116")
ap = argparse.ArgumentParser(); ap.add_argument("--requests", default=os.path.join(_ROOT, "spend-map", "requests.jsonl.gz")); ap.add_argument("--start"); ap.add_argument("--end"); ap.add_argument("--out", default=os.path.join(_ROOT, "instructions")); a = ap.parse_args()
R = {"claude-opus-5-5": (4, .20, 5, 8), "claude-sonnet-5-5": (2, .10, 2.5, 4), "claude-fable-5-2": (10, .25, 12.5, 20), "claude-fable-5-1": (10, .25, 12.5, 20)}
HS, HL = (.10, .01, .125, .20), (.50, .05, .625, 1.0)
DEF = (5, .5, 6.25, 10)
def rates(m, ctx):
    if m.startswith("claude-haiku-5-5"): return HL if ctx > 100_000 else HS
    for k, v in R.items():
        if m.startswith(k): return v
    return DEF
ORDER = ["residual", "system_prompt", "instr:CLAUDE.md-user", "instr:MEMORY.md", "AGENTS.md", "hook_context", "skill_list", "deferred_tool_list", "agent_list", "mcp_instructions", "misc"]
sess = {}
for l in open(os.path.join(a.out, "sessions.jsonl")):
    d = json.loads(l); pre = d["pre"]; p = collections.defaultdict(float)
    for k, v in pre.items():
        if k.startswith("hook_success"): continue
        t = v / 4
        if k in ORDER[1:6] or k in ORDER[6:10]: p[k] += t
        elif k.startswith("instr:other"): p["AGENTS.md"] += t
        else: p["misc"] += t
    i, o, w5, w1, cr = d["first_usage"]; first_total = i + w5 + w1 + cr
    measured = sum(p.values()) + d["first_user_chars"] / 4
    p["residual"] = max(0.0, first_total - measured)
    late = dict(sessionstart=(d.get("late_hook_chars") or {}).get("SessionStart", 0) / 4,
                instr=(d.get("late_att") or {}).get("instructions", 0) * (p["instr:CLAUDE.md-user"] + p["instr:MEMORY.md"] + p["AGENTS.md"]),
                skills=(d.get("late_att") or {}).get("skill_listing", 0) * p["skill_list"])
    sess[d["unit"]] = dict(parts=p, seat=d["seat_label"], late=late, model=d["first_model"], first_ts=d["first_ts"])
START, END = _window(a)
WIN = {"full": START, "complete": max(START, (os.environ.get("AUDIT_COMPLETE_FROM") or "0000-01-01T00:00:00")[:19])}
acc = collections.defaultdict(lambda: collections.defaultdict(float))
miss = collections.Counter()
for line in gzip.open(a.requests, "rt"):
    r = json.loads(line)
    if r["harness"] != "claude": continue
    u = sess.get(r["unit"])
    if u is None: miss["unit_not_in_sessions"] += 1; continue
    ts = r["ts"][:19]
    if ts > END: continue
    m = r["model"]; ctx = r["ctx"]; ri, rr, w5, w1 = rates(m, ctx)
    cr, c5, c1, inp = r["cr"], r["cw5m"], r["cw1h"], r["inp"]
    cwt = c5 + c1
    wp = (c5 * w5 + c1 * w1) / cwt if cwt else 0   # blended write price per Mtok
    is_sonnet = m.startswith("claude-sonnet-5-5")
    pos = 0.0
    seat = u["seat"]
    for name in ORDER:
        t = u["parts"].get(name, 0.0)
        if t <= 0: continue
        a0, b0 = pos, pos + t; pos = b0
        rd = max(0.0, min(b0, cr) - a0)
        wr = max(0.0, min(b0, cr + cwt) - max(a0, cr))
        fr = max(0.0, min(b0, cr + cwt + inp) - max(a0, cr + cwt))
        cost = (rd * rr + wr * wp + fr * ri) / 1e6
        for w, t0 in WIN.items():
            if ts >= t0:
                for s in (seat, "ALL"):
                    g = acc[(w, s)]
                    g["$" + name] += cost; g["read_tok:" + name] += rd; g["write_tok:" + name] += wr
                    if is_sonnet: g["sonnet_read_tok:" + name] += rd
    for w, t0 in WIN.items():
        if ts >= t0:
            for s in (seat, "ALL"):
                g = acc[(w, s)]
                g["requests"] += 1; g["total_cost_primary"] += r["cost"]
                g["total_cost_s20"] += r.get("cost_s20", r["cost"])
# re-injection after compact/resume: write price at the session's first model 1h rate, lower bound
for unit, u in sess.items():
    if not (WIN["full"] <= u["first_ts"][:19] <= END): continue
    w1 = rates(u["model"] or "", 0)[3]
    for k, t in u["late"].items():
        c = t * w1 / 1e6
        for w, t0 in WIN.items():
            if u["first_ts"][:19] >= t0:
                for s in (u["seat"], "ALL"):
                    acc[(w, s)]["reinject_tok:" + k] += t; acc[(w, s)]["reinject_$:" + k] += c
rows = []
for (w, s), g in acc.items():
    row = dict(window=w, seat=s, requests=int(g["requests"]), total_primary=round(g["total_cost_primary"], 1), total_s20=round(g["total_cost_s20"], 1))
    tot = 0
    for n in ORDER:
        row["$" + n] = round(g["$" + n], 1); tot += g["$" + n]
        row["tok_per_req:" + n] = round((g["read_tok:" + n] + g["write_tok:" + n]) / g["requests"]) if g["requests"] else 0
        row["s20_extra:" + n] = round(g["sonnet_read_tok:" + n] * 0.10 / 1e6, 1)
    row["$fixed_measured"] = round(tot - g["$residual"], 1); row["$fixed_incl_residual"] = round(tot, 1)
    for k in ("sessionstart", "instr", "skills"):
        row["reinject_tok:" + k] = round(g["reinject_tok:" + k]); row["reinject_$:" + k] = round(g["reinject_$:" + k], 1)
    rows.append(row)
rows.sort(key=lambda r: (r["window"], r["seat"] != "ALL", -r["total_primary"]))
keys = list(rows[0].keys())
with open(os.path.join(a.out, "fixed_cost.csv"), "w", newline="") as fh:
    wr = csv.DictWriter(fh, fieldnames=keys); wr.writeheader(); wr.writerows(rows)
print("misses:", dict(miss))
hdr = "%-9s %-20s %7s %8s %8s %8s " % ("window", "seat", "reqs", "total$", "meas$", "+resid$") + " ".join("%7s" % n[:7] for n in ORDER)
print(hdr)
for r in rows:
    print("%-9s %-20s %7d %8.0f %8.0f %8.0f " % (r["window"], r["seat"][:20], r["requests"], r["total_primary"], r["$fixed_measured"], r["$fixed_incl_residual"]) + " ".join("%7.0f" % r["$" + n] for n in ORDER))
for r in rows:
    if r["seat"] == "ALL": print(r["window"], "tok/req", {n: r["tok_per_req:" + n] for n in ORDER}, "reinject$", {k: r["reinject_$:" + k] for k in ("sessionstart", "instr", "skills")}, "s20 total", r["total_s20"])
