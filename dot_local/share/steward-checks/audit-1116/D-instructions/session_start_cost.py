#!/usr/bin/env python3
"""Cost of starting sessions: the cache write on each session's first request, by seat, and the part due to fixed instructions.
    python3 session_start_cost.py [--start ISO --end ISO] [--out DIR]   (--out defaults to $AUDIT_OUT/instructions, where instruction_load.py wrote sessions.jsonl)
Input rates ($/Mtok input): opus-5-5 4, sonnet-5-5 2, haiku-5-5 0.1 (<=100K prompt), fable-5-2 priced as fable-5-1 = 10, other = 5 (flagged).
Write price = input x 1.25 (5m) or x 2.0 (1h). Window: first request timestamp in 'full' or 'complete' (from AUDIT_COMPLETE_FROM; unset, the two agree).
fixed share = measured parts except first_user, chars/4, capped at tokens written (the shared system+tool prefix is a cache read)."""
import argparse, datetime as dt, json, os
from collections import defaultdict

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
ap = argparse.ArgumentParser(); ap.add_argument("--start"); ap.add_argument("--end"); ap.add_argument("--out", default=os.path.join(os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116"), "instructions")); a = ap.parse_args()
IN = {"claude-opus-5-5": 4, "claude-sonnet-5-5": 2, "claude-haiku-5-5": 0.1, "claude-fable-5-2": 10}
START, END = _window(a)
S = {"full": START, "complete": max(START, (os.environ.get("AUDIT_COMPLETE_FROM") or "0000-01-01T00:00:00")[:19])}
agg = defaultdict(lambda: defaultdict(float)); other = set()
for l in open(os.path.join(a.out, "sessions.jsonl")):
    d = json.loads(l); i, o, w5, w1, cr = d["first_usage"]
    m = d["first_model"]; r = IN.get(m)
    if r is None:
        r = 5; other.add(m)
    cost = (w5 * 1.25 + w1 * 2.0) * r / 1e6
    seat = d["seat_label"]
    pre = d["pre"]
    fixed = sum(v for k, v in pre.items() if not k.startswith("hook_success")) / 4
    for w, t0 in S.items():
        if t0 <= d["first_ts"][:19] <= END:
            for key in (seat, "ALL"):
                g = agg[(w, key)]
                g["sessions"] += 1; g["written_tok"] += w5 + w1; g["read_tok"] += cr; g["write_cost"] += cost
                g["fixed_tok_written"] += min(fixed, w5 + w1)
                g["fixed_cost"] += cost * (min(fixed, w5 + w1) / (w5 + w1) if (w5 + w1) else 0)
out = {"%s|%s" % k: {x: round(y, 2) for x, y in v.items()} for k, v in agg.items()}
json.dump(dict(rows=out, unpriced_models_assumed_5=sorted(other)), open(os.path.join(a.out, "session_start_cost.json"), "w"), indent=1)
print("%-9s %-22s %6s %12s %10s %10s %10s" % ("window", "seat", "sess", "written_tok", "write_$", "fixed_$", "avg_wr_tok"))
for (w, k), v in sorted(agg.items(), key=lambda kv: (kv[0][0], -kv[1]["write_cost"])):
    print("%-9s %-22s %6d %12d %10.1f %10.1f %10d" % (w, k[:22], v["sessions"], v["written_tok"], v["write_cost"], v["fixed_cost"], v["written_tok"] / v["sessions"]))
print("assumed-5 models:", sorted(other))
