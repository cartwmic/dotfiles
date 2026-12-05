#!/usr/bin/env python3
"""Piece C of the token audit: where wall-clock time went.
Usage: nice -n 10 python3 time_map.py --start ISO_START --end ISO_END [--out DIR]   (--out defaults to $AUDIT_OUT/time-map)
Stages (each caches its output in <out>; --fresh redoes them): t3_snapshot.py, scan_transcripts.py, gh PRs, analysis.
Everything it prints and every table it writes is registered in <out>/queries.md with a q-id."""
import argparse, collections, csv, importlib.util, json, math, os, re, subprocess, sys, time
from datetime import datetime, timezone, timedelta

sys.dont_write_bytecode = True  # it loads t3_snapshot.py and scan_transcripts.py from its own folder; leave no __pycache__ there
HERE = os.path.dirname(os.path.abspath(__file__))
COMPLETE_FROM = os.environ.get("AUDIT_COMPLETE_FROM") or "1970-01-01T00:00:00.000Z"  # the "complete" window starts here; unset, it is the whole window
REVIEW_DIR = os.path.expanduser("~/.local/share/agent-traces/emitted/review")


def load_mod(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def iso(s):
    s = s.strip()
    if s.endswith("Z") and "." not in s:
        s = s[:-1] + ".000Z"
    return s


def ts(s):
    if not s:
        return None
    s = iso(s)
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0" + s[19:-1])


def fmt_ts(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%m-%d %H:%MZ")


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100.0
    f = math.floor(k)
    c = min(f + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def med(xs):
    return pct(xs, 50)


def hm(sec):
    if sec is None:
        return "-"
    if sec < 90:
        return "%.0fs" % sec
    if sec < 5400:
        return "%.1fm" % (sec / 60)
    return "%.1fh" % (sec / 3600)


Q = []   # (id, what, how, outfile)


def q(qid, what, how, outfile):
    Q.append((qid, what, how, outfile))


def write_csv(out, name, header, rows):
    p = os.path.join(out, name)
    with open(p, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return name


# ------------------------------------------------------------------ seat labels
INST_SEAT = {"seat-lead": "lead", "seat-builder": "builder", "seat-planner": "planner", "seat-reviewer": "reviewer",
             "coordinator": "coordinator-inst", "claudeAgent": "default-inst", "pi": "pi", "pi-lead": "pi-lead", "codex": "codex"}
SEAT_RE = re.compile(r"Seat:\s*([A-Za-z]+)")
KNOWN_SEATS = {"coordinator", "lead", "planner", "reviewer", "builder", "browser"}


def classify_prompt(head, scan):
    c = scan.prompt_class(head)
    if c != "other_user":
        return c
    h = head.lstrip()
    if h.startswith("Background command") or h.startswith("Background task"):
        return "background_cmd_done"
    if h.startswith("From "):
        return "agent_message"
    if h.startswith("Continue where you left off") or h.startswith("Agent terminated early"):
        return "resume_after_error"
    if h.startswith("/compact"):
        return "compact"
    if re.match(r"^(mcp:|thread:)", h):
        return "agent_message"
    return "other_user"


# ------------------------------------------------------------------ main analysis
def analyze(args, snap, tr, prs, scan):
    out = args.out
    S = ts(iso(args.start))
    E = ts(iso(args.end))
    C = ts(COMPLETE_FROM)
    res = {}
    lines = []   # printed report

    def P(s=""):
        lines.append(s)
        print(s)

    threads = snap["threads"]
    msgs = snap["msgs"]

    # first brief per thread -> seat by Seat: line; else instance
    first_msg = {}
    for mid, m in msgs.items():
        t = first_msg.get(m["tid"])
        if t is None or m["created"] < t["created"]:
            first_msg[m["tid"]] = m
    seat_method = collections.Counter()

    def thread_seat(tid):
        th = threads.get(tid) or {}
        fm = first_msg.get(tid)
        # delegate_task children: thread:delegated-task:*; in-session Agent-tool children: thread:subagent:* / thread:provider:*
        if tid.startswith("thread:delegated-task:"):
            pre = "dt:"
        elif tid.startswith(("thread:subagent:", "thread:provider:")):
            pre = "agent-tool:"
        else:
            pre = ""
        if th.get("inst") in ("pi", "pi-lead", "codex"):
            return pre + th["inst"]
        if fm:
            m = SEAT_RE.search(fm["head"][:600])
            if m and m.group(1).lower() in KNOWN_SEATS:
                return pre + m.group(1).lower()
        return pre + INST_SEAT.get(th.get("inst"), th.get("inst") or "unknown")

    tseat = {}
    for tid in threads:
        tseat[tid] = thread_seat(tid)
    for tid, th in threads.items():
        fm = first_msg.get(tid)
        m = SEAT_RE.search(fm["head"][:600]) if fm else None
        if tid.startswith(("thread:delegated-task:", "thread:subagent:", "thread:provider:")):
            seat_method["child_thread"] += 1
        elif m and m.group(1).lower() in KNOWN_SEATS:
            seat_method["seat_line"] += 1
        else:
            seat_method["instance"] += 1

    # ---------------- runs
    runs = []
    for r in snap["runs"]:
        rq = ts(r["req"])
        st = ts(r["started"])
        cp = ts(r["comp"])
        runs.append(dict(r, status=r["st"], rq=rq, st=st, cp=cp, seat=tseat.get(r["tid"], INST_SEAT.get(r["inst"], r["inst"]))))
    for r in runs:
        r["live"] = r["cp"] is None  # still running at snapshot time
        end_t = r["cp"] if r["cp"] is not None else E
        r["a0"] = r["st"] if r["st"] is not None else None
        r["a1"] = min(end_t, E) if r["st"] is not None else None
        r["active"] = max(0.0, r["a1"] - max(r["a0"], S)) if r["a0"] is not None and r["a1"] > max(r["a0"], S) else 0.0
        r["queue"] = (r["st"] - r["rq"]) if r["st"] is not None else None
        r["dur"] = (r["cp"] - r["st"]) if (r["cp"] is not None and r["st"] is not None) else None
    by_thread = collections.defaultdict(list)
    for r in runs:
        by_thread[r["tid"]].append(r)
    for tid in by_thread:
        by_thread[tid].sort(key=lambda r: r["rq"])

    # queue cause: was the previous run of the same thread still active when this one was requested?
    q_busy = q_other = 0
    qb_sum = qo_sum = 0.0
    for tid, rs in by_thread.items():
        for i, r in enumerate(rs):
            if r["queue"] is None or r["queue"] < 5:
                continue
            prev = rs[i - 1] if i else None
            if prev and (prev["cp"] is None or prev["cp"] > r["rq"]):
                q_busy += 1
                qb_sum += r["queue"]
            else:
                q_other += 1
                qo_sum += r["queue"]
    res["queue_cause"] = dict(prev_run_still_active=q_busy, other=q_other, busy_hours=qb_sum / 3600, other_hours=qo_sum / 3600)

    def win(rs, since):
        return [r for r in rs if S <= r["rq"] < E and r["rq"] >= since]

    # ---------------- per-seat run table (both windows)
    P("== 1. T3 runs per seat (one run = one provider turn). active = started -> completed; queue = requested -> started")
    seat_rows = []
    for label, since in (("full", S), ("complete", C)):
        P("-- window: %s (runs requested in window, %s..%s)" % (label, fmt_ts(max(S, since)), fmt_ts(E)))
        P("%-20s %6s %8s %9s %9s %9s %9s %9s %9s %7s" % ("seat", "runs", "threads", "act_hrs", "dur_med", "dur_p90", "q_med", "q_p90", "q_hrs", "failed"))
        bys = collections.defaultdict(list)
        for r in win(runs, since):
            bys[r["seat"]].append(r)
        tot = [0, 0, 0.0, 0.0]
        for seat in sorted(bys, key=lambda s: -sum(x["active"] for x in bys[s])):
            rs = bys[seat]
            durs = [x["dur"] for x in rs if x["dur"] is not None and x["st"] is not None]
            qs = [x["queue"] for x in rs if x["queue"] is not None]
            act = sum(x["active"] for x in rs) / 3600
            row = [label, seat, len(rs), len({x["tid"] for x in rs}), round(act, 1), round(med(durs) or 0, 1), round(pct(durs, 90) or 0, 1),
                   round(med(qs) or 0, 1), round(pct(qs, 90) or 0, 1), round(sum(qs) / 3600, 1), 0]
            nfail = sum(1 for x in rs if x["status"] == "failed")
            row[-1] = nfail
            seat_rows.append(row)
            P("%-20s %6d %8d %9.1f %9s %9s %9s %9s %9.1f %7d" % (seat, len(rs), len({x["tid"] for x in rs}), act, hm(med(durs)), hm(pct(durs, 90)),
                                                                hm(med(qs)), hm(pct(qs, 90)), sum(qs) / 3600, nfail))
            tot[0] += len(rs)
            tot[2] += act
            tot[3] += sum(qs) / 3600
        P("%-20s %6d %8s %9.1f %9s %9s %9s %9s %9.1f" % ("TOTAL", tot[0], "", tot[2], "", "", "", "", tot[3]))
    write_csv(out, "t3_runs_by_seat.csv", ["window", "seat", "runs", "threads", "active_hours", "dur_median_s", "dur_p90_s", "queue_median_s", "queue_p90_s", "queue_hours", "failed"], seat_rows)
    q("q1", "T3 runs per seat: runs, active hours, run duration and queue time (requestedAt->startedAt)",
      "time_map.py stage t3 (t3_snapshot.py: SELECT ... FROM orchestration_v2_projection_runs WHERE requested_at<=end AND (completed_at IS NULL OR completed_at>=start); seat = Seat: line of the thread's first brief, else provider instance) -> analyze()", "t3_runs_by_seat.csv; printed table 1")
    qc = res["queue_cause"]
    P("queue > 5s: %d runs waited because the same thread's previous run was still active (%.1f h total); %d for other reasons, i.e. start-up/capacity (%.1f h)" % (
        qc["prev_run_still_active"], qc["busy_hours"], qc["other"], qc["other_hours"]))
    longq = [r for r in runs if r["queue"] is not None and r["queue"] > 600 and S <= r["rq"] < E]
    # union of waiting intervals per thread (two wakes queued behind the same run count once)
    def qunion(rs):
        by = collections.defaultdict(list)
        for r in rs:
            by[r["tid"]].append((r["rq"], r["st"]))
        tot = 0.0
        per_seat = collections.Counter()
        for tid, iv in by.items():
            u = 0.0
            cs = ce = None
            for a, b in sorted(iv):
                if cs is None:
                    cs, ce = a, b
                elif a <= ce:
                    ce = max(ce, b)
                else:
                    u += ce - cs
                    cs, ce = a, b
            if cs is not None:
                u += ce - cs
            tot += u
            per_seat[tseat.get(tid, "?")] += u / 3600
        return tot, per_seat
    for label, since in (("full", S), ("complete", C)):
        sel = [r for r in longq if r["rq"] >= since]
        tot_u, ps = qunion(sel)
        P("runs that waited >10 min to start, %s: %d runs; summed %.0f h; de-duplicated per thread %.0f h; by seat (h): %s" % (
            label, len(sel), sum(r["queue"] for r in sel) / 3600, tot_u / 3600, ", ".join("%s %.0f" % kv for kv in ps.most_common(5))))
    # what was the blocking run? previous run of the same thread at the moment of the request
    kinds = collections.Counter()
    for r in sorted(longq, key=lambda r: -r["queue"])[:3]:
        rs = by_thread[r["tid"]]
        blk = [x for x in rs if x["st"] is not None and x["st"] < r["rq"] and (x["cp"] is None or x["cp"] > r["rq"])]
        b = blk[-1] if blk else None
        m = msgs.get(r["umid"])
        P("   e.g. %s queued %s (%s..%s); trigger %s; blocking run: %s" % ((threads.get(r["tid"]) or {}).get("title", "")[:40], hm(r["queue"]), fmt_ts(r["rq"]), fmt_ts(r["st"]),
          (m["head"][:40] if m else "?"), ("ordinal %s started %s, %s, ran %s" % (b["ord"], fmt_ts(b["st"]), b["status"], hm((b["cp"] or E) - b["st"]))) if b else "none found"))
    for r in longq:
        rs = by_thread[r["tid"]]
        blk = [x for x in rs if x["st"] is not None and x["st"] < r["rq"] and (x["cp"] is None or x["cp"] > r["rq"])]
        kinds[blk[-1]["status"] if blk else "no active run"] += 1
    P("   status of the run that was blocking, over all %d long-queued runs: %s" % (len(longq), dict(kinds)))
    q("q2b", "Runs that waited >10 min between requestedAt and startedAt", "analyze(): runs.queue>600", "printed line under table 1")
    q("q2", "Why runs queued: previous run of same thread still active vs other", "analyze(): compare run.requested with previous run.completed in the same thread", "printed line under table 1")

    # ---------------- thread lifetimes
    P()
    P("== 2. Thread (session) lifetimes and run counts per seat (threads that had a run in the window)")
    life_rows = []
    for label, since in (("full", S), ("complete", C)):
        P("-- window: %s" % label)
        P("%-20s %7s %10s %10s %10s %9s %9s %9s" % ("seat", "threads", "life_med", "life_p90", "life_max", "runs_med", "runs_p90", "busy%med"))
        bys = collections.defaultdict(list)
        for tid, rs in by_thread.items():
            rs2 = [r for r in rs if S <= r["rq"] < E and r["rq"] >= since]
            if not rs2:
                continue
            first = max(min(r["rq"] for r in rs2), since)
            last = min(max((r["cp"] or E) for r in rs2), E)
            life = last - first
            act = sum(r["active"] for r in rs2)
            bys[tseat.get(tid, "?")].append((life, len(rs2), act / life if life > 60 else None))
        for seat in sorted(bys, key=lambda s: -len(bys[s])):
            v = bys[seat]
            lives = [x[0] for x in v]
            rcs = [x[1] for x in v]
            bz = [x[2] for x in v if x[2] is not None]
            P("%-20s %7d %10s %10s %10s %9.0f %9.0f %8.0f%%" % (seat, len(v), hm(med(lives)), hm(pct(lives, 90)), hm(max(lives)), med(rcs), pct(rcs, 90), 100 * (med(bz) or 0)))
            life_rows.append([label, seat, len(v), round(med(lives)), round(pct(lives, 90)), round(max(lives)), med(rcs), pct(rcs, 90), round(med(bz) or 0, 3)])
    write_csv(out, "t3_thread_lifetimes.csv", ["window", "seat", "threads", "life_median_s", "life_p90_s", "life_max_s", "runs_median", "runs_p90", "busy_fraction_median"], life_rows)
    q("q3", "Thread lifetimes (first run requested -> last run completed, clamped to window), runs per thread, busy fraction", "analyze() over snapshot runs", "t3_thread_lifetimes.csv")

    # ---------------- between-run gaps (what a thread waits on)
    P()
    P("== 3. Waits between runs of a thread: previous run completed -> next run requested, by what woke it")
    gap_rows = []
    gaps_by_trig = {}
    for label, since in (("full", S), ("complete", C)):
        P("-- window: %s" % label)
        P("%-26s %7s %9s %9s %9s %11s" % ("woken by", "n", "med", "p90", "max", "total_hrs"))
        g = collections.defaultdict(list)
        g_seat = collections.defaultdict(lambda: collections.defaultdict(list))
        for tid, rs in by_thread.items():
            for i in range(1, len(rs)):
                a, b = rs[i - 1], rs[i]
                if a["cp"] is None or b["rq"] < S or b["rq"] >= E or b["rq"] < since:
                    continue
                gap = b["rq"] - a["cp"]
                if gap < 0:
                    continue
                m = msgs.get(b["umid"])
                trig = classify_prompt(m["head"], scan) if m else "unknown"
                g[trig].append(gap)
                g_seat[tseat.get(tid, "?")][trig].append(gap)
        for trig in sorted(g, key=lambda t: -sum(g[t])):
            v = g[trig]
            P("%-26s %7d %9s %9s %9s %11.1f" % (trig, len(v), hm(med(v)), hm(pct(v, 90)), hm(max(v)), sum(v) / 3600))
            gap_rows.append([label, "ALL", trig, len(v), round(med(v)), round(pct(v, 90)), round(max(v)), round(sum(v) / 3600, 2)])
        gaps_by_trig[label] = g
        for seat in ("coordinator", "coordinator-inst", "lead", "builder", "reviewer", "planner", "default-inst"):
            if seat not in g_seat:
                continue
            tt = sum(sum(v) for v in g_seat[seat].values()) / 3600
            top = sorted(g_seat[seat].items(), key=lambda kv: -sum(kv[1]))[:4]
            P("   %-14s idle-between-runs %.0f h; top wakers: %s" % (seat, tt, "; ".join("%s %.0fh (n=%d, med %s)" % (k, sum(v) / 3600, len(v), hm(med(v))) for k, v in top)))
            for k, v in g_seat[seat].items():
                gap_rows.append([label, seat, k, len(v), round(med(v)), round(pct(v, 90)), round(max(v)), round(sum(v) / 3600, 2)])
    write_csv(out, "t3_gaps_by_waker.csv", ["window", "seat", "woken_by", "n", "median_s", "p90_s", "max_s", "total_hours"], gap_rows)
    q("q4", "Idle gap between a thread's runs (prev completed -> next requested) classified by the next run's trigger message head", "analyze(): orchestration_v2_projection_messages(role=user) head matched by scan_transcripts.prompt_class", "t3_gaps_by_waker.csv")

    # run-and-wake job durations (key encodes job start)
    P()
    P("== 4. run-and-wake jobs: duration (job start encoded in key -> wake message created) and exit code")
    raw = re.compile(r"\[run-and-wake k:(\d{8}T\d{6})Z-[0-9a-z]+\] job finished: exit (\d+)")
    jobs = []
    for mid, m in msgs.items():
        mm = raw.match(m["head"])
        if mm and ts(m["created"]) is not None and S <= ts(m["created"]) < E:
            st = datetime.strptime(mm.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp()
            jobs.append((ts(m["created"]), ts(m["created"]) - st, int(mm.group(2)), m["tid"]))
    for label, since in (("full", S), ("complete", C)):
        j = [x for x in jobs if x[0] >= since]
        d = [x[1] for x in j if 0 <= x[1] < 86400]
        bad = [x for x in j if x[2] != 0]
        P("%s: %d jobs, duration med %s p90 %s max %s, sum %.1f h; non-zero exit %d (%.0f%%)" % (label, len(j), hm(med(d)), hm(pct(d, 90)), hm(max(d) if d else None), sum(d) / 3600, len(bad), 100 * len(bad) / max(1, len(j))))
        res["rw_" + label] = dict(n=len(j), med=med(d), p90=pct(d, 90), sum_h=sum(d) / 3600, bad=len(bad))
    write_csv(out, "run_and_wake_jobs.csv", ["woke_at_epoch", "duration_s", "exit", "thread"], [[round(a), round(b), c, d] for a, b, c, d in jobs])
    q("q5", "run-and-wake job durations and exit codes from wake messages '[run-and-wake k:<start>-<id>] job finished: exit N'", "analyze(): regex over snapshot user messages", "run_and_wake_jobs.csv")

    # ---------------- concurrency
    P()
    P("== 5. Parallelism: active runs over time (sweep over run started->completed intervals; includes time a run waits inside a tool)")
    ev = []
    seat_ev = collections.defaultdict(list)
    for r in runs:
        if r["a0"] is None:
            continue
        a, b = max(r["a0"], S), r["a1"]
        if b <= a:
            continue
        ev.append((a, 1))
        ev.append((b, -1))
        seat_ev[r["seat"]].append((a, b))
    ev.sort()
    hours = int((E - S) // 3600) + 1
    busy = [0.0] * hours            # integral of concurrency per hour (agent-seconds)
    anyact = [0.0] * hours          # seconds with >=1 active run
    peak = [0] * hours
    cur = 0
    last = S
    for t, d in ev + [(E, 0)]:
        t = min(t, E)
        if t > last:
            # spread [last,t] over hour buckets
            a = last
            while a < t:
                h = int((a - S) // 3600)
                b = min(t, S + (h + 1) * 3600)
                busy[h] += cur * (b - a)
                if cur > 0:
                    anyact[h] += b - a
                peak[h] = max(peak[h], cur)
                a = b
            last = t
        cur += d
    hrows = []
    for h in range(hours):
        hs = S + h * 3600
        hrows.append([datetime.fromtimestamp(hs, timezone.utc).strftime("%Y-%m-%dT%H:00:00Z"), round(busy[h] / 3600, 2), peak[h], round(anyact[h] / 3600, 2)])
    write_csv(out, "concurrency_hourly.csv", ["hour_utc", "mean_active_runs", "peak_active_runs", "fraction_hour_with_any_run"], hrows)
    for label, since in (("full", S), ("complete", C)):
        hh = [r for r in hrows if ts(r[0]) >= since]
        means = [r[1] for r in hh]
        pk = [r[2] for r in hh]
        P("%s: %d hours; mean active runs per hour: median %.1f, p90 %.1f, max %.1f; peak within-hour: median %d, max %d; agent-hours summed %.0f over %.0f wall hours" % (
            label, len(hh), med(means), pct(means, 90), max(means), med(pk), max(pk), sum(means), len(hh)))
        res["conc_" + label] = dict(median=med(means), p90=pct(means, 90), max=max(means), peak_max=max(pk), sum=sum(means), hours=len(hh))
        zero = [r for r in hh if r[3] < 0.05]
        P("   hours with (almost) no active run: %d of %d" % (len(zero), len(hh)))
    # per-seat share of agent-hours
    P("agent-hours by seat (active run time, full window): " + ", ".join(
        "%s %.0f" % (s, sum(b - a for a, b in v) / 3600) for s, v in sorted(seat_ev.items(), key=lambda kv: -sum(b - a for a, b in kv[1]))))
    q("q6", "Hourly concurrency: time-weighted mean active runs, peak, fraction of the hour with any run", "analyze(): sweep line over runs.startedAt->completedAt, clamped to [start,end]", "concurrency_hourly.csv")

    # idle gaps: periods with no active run
    P()
    P("== 6. Idle gaps: stretches with no active run at all (>=10 min), full window")
    iv = sorted((max(r["a0"], S), r["a1"]) for r in runs if r["a0"] is not None and r["a1"] > max(r["a0"], S))
    gaps = []
    cs = S
    ce = None
    cur_end = S
    for a, b in iv:
        if a > cur_end + 600:
            gaps.append((cur_end, a))
        cur_end = max(cur_end, b)
    if E > cur_end + 600:
        gaps.append((cur_end, E))
    tot_idle = sum(b - a for a, b in gaps)
    P("%d gaps >=10 min, total %.1f h of %.1f h window (%.0f%%); longest: %s" % (len(gaps), tot_idle / 3600, (E - S) / 3600, 100 * tot_idle / (E - S),
                                                                                "; ".join("%s..%s (%s)" % (fmt_ts(a), fmt_ts(b), hm(b - a)) for a, b in sorted(gaps, key=lambda g: g[0] - g[1])[:6])))
    night = sum(b - a for a, b in gaps if 7 <= datetime.fromtimestamp(a, timezone.utc).hour < 15)
    P("   %.1f of those %.1f idle hours start between 23:00 and 07:00 PT" % (night / 3600, tot_idle / 3600))
    write_csv(out, "idle_gaps.csv", ["from_utc", "to_utc", "minutes"], [[fmt_ts(a), fmt_ts(b), round((b - a) / 60)] for a, b in gaps])
    q("q7", "Gaps >=10 minutes with zero active runs", "analyze(): complement of union of run intervals", "idle_gaps.csv")
    res["idle"] = dict(n=len(gaps), hours=tot_idle / 3600)

    # ---------------- sub agents (Agent tool children)
    P()
    P("== 7. Agent-tool subagents (T3 subagents table): durations")
    sa = [s for s in snap["subagents"] if s["start"] and s["comp"]]
    for label, since in (("full", S), ("complete", C)):
        d = [ts(s["comp"]) - ts(s["start"]) for s in sa if S <= ts(s["start"]) < E and ts(s["start"]) >= since]
        if d:
            P("%s: %d subagents, median %s, p90 %s, max %s, sum %.0f h" % (label, len(d), hm(med(d)), hm(pct(d, 90)), hm(max(d)), sum(d) / 3600))
            res["sub_" + label] = dict(n=len(d), med=med(d), p90=pct(d, 90), sum_h=sum(d) / 3600)

    q("q7b", "Agent-tool subagent durations from orchestration_v2_projection_subagents (startedAt->completedAt)", "t3_snapshot.py subagents + analyze()", "printed table 7")
    # ---------------- transcripts: turn split by seat
    P()
    P("== 8. Transcript turns: where a turn's time goes (turn = one prompt arrival -> last model/tool event before the next prompt)")
    P("   Model time = request sent -> last response record. Tool time = union of tool_use -> tool_result. other = hooks, startup, permission waits, unattributed.")
    native = snap["native"]
    meth = collections.Counter()
    sess_seat = {}
    for s in tr["sessions"]:
        sid = s["sid"]
        if s["sub"]:
            lab = "agent-tool-subagent"
            meth["subagent_file"] += 1
        elif s["seat_line"] in KNOWN_SEATS:
            lab = s["seat_line"]
            meth["seat_line"] += 1
        elif sid in native:
            tid = native[sid][0]
            lab = tseat.get(tid) or INST_SEAT.get(native[sid][1], native[sid][1])
            meth["t3_native"] += 1
        else:
            lab = "unknown"
            meth["none"] += 1
        sess_seat[sid] = lab
    P("seat attribution of transcript sessions: " + ", ".join("%s=%d" % kv for kv in meth.items()) + " | scan stats: " + json.dumps(tr["stats"]))
    res["seat_method_tr"] = dict(meth)
    res["scan_stats"] = tr["stats"]
    turn_rows = []
    cls_rows = []
    for label, since in (("full", S), ("complete", C)):
        P("-- window: %s (turns starting in window; main sessions, subagent files separate)" % label)
        P("%-22s %7s %8s %8s %8s %8s %8s %8s %9s" % ("seat", "turns", "dur_med", "dur_p90", "model%", "tool%", "other%", "waittool%", "turn_hrs"))
        agg = collections.defaultdict(lambda: dict(n=0, d=[], mod=0.0, tool=0.0, dur=0.0, wait=0.0, busy=0.0, req=0))
        tool_agg = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0.0]))
        for s in tr["sessions"]:
            lab = sess_seat[s["sid"]]
            a = agg[lab]
            for t in s["turns"]:
                if not (S <= t[0] < E and t[0] >= since):
                    continue
                a["n"] += 1
                a["d"].append(t[1])
                a["dur"] += t[1]
                a["mod"] += t[2]
                a["tool"] += t[3]
                a["busy"] += t[4]
                a["wait"] += t[8]
                a["req"] += t[5]
            # tool classes by session seat, only meaningful per-session (not clipped to window): restrict to sessions starting in window
            if s["first"] >= since and S <= s["first"] < E:
                for cl, v in s["tools"].items():
                    tool_agg[lab][cl][0] += v[0]
                    tool_agg[lab][cl][1] += v[1]
        for lab in sorted(agg, key=lambda l: -agg[l]["dur"]):
            a = agg[lab]
            if not a["n"]:
                continue
            P("%-22s %7d %8s %8s %7.0f%% %7.0f%% %7.0f%% %8.0f%% %9.1f" % (lab, a["n"], hm(med(a["d"])), hm(pct(a["d"], 90)), 100 * a["mod"] / a["dur"],
                                                                      100 * a["tool"] / a["dur"], 100 * (a["dur"] - a["busy"]) / a["dur"], 100 * a["wait"] / a["dur"], a["dur"] / 3600))
            turn_rows.append([label, lab, a["n"], round(med(a["d"]), 1), round(pct(a["d"], 90), 1), round(a["dur"] / 3600, 2),
                              round(a["mod"] / 3600, 2), round(a["tool"] / 3600, 2), round((a["dur"] - a["busy"]) / 3600, 2), round(a["wait"] / 3600, 2), a["req"]])
        # tool classes per seat, top by seconds
        for lab in ("coordinator", "lead", "builder", "reviewer", "planner", "coordinator-inst", "default-inst", "agent-tool-subagent"):
            if lab not in tool_agg:
                continue
            top = sorted(tool_agg[lab].items(), key=lambda kv: -kv[1][1])[:7]
            P("   %-18s tool time by class: %s" % (lab, "; ".join("%s %.1fh (n=%d)" % (k, v[1] / 3600, v[0]) for k, v in top)))
        for lab, cls in tool_agg.items():
            for k, v in cls.items():
                cls_rows.append([label, lab, k, v[0], round(v[1])])
    write_csv(out, "transcript_turns_by_seat.csv", ["window", "seat", "turns", "dur_median_s", "dur_p90_s", "turn_hours", "model_hours", "tool_hours", "other_hours", "wait_tool_hours", "requests"], turn_rows)
    write_csv(out, "transcript_tool_classes.csv", ["window", "seat", "class", "calls", "seconds"], cls_rows)
    q("q8", "Per-seat turn durations split into model, tool and other time; tool time by class", "scan_transcripts.py (api-request ts -> last assistant record; tool_use record -> tool_result record) then analyze()", "transcript_turns_by_seat.csv, transcript_tool_classes.csv")

    # long tool waits
    P()
    P("== 9. Long tool calls (>=30 s) by class: where tool time sits (sessions in window)")
    lt = collections.defaultdict(list)
    for s in tr["sessions"]:
        for cl, t0, d, hint in s["long_tools"]:
            if t0 >= S and t0 < E:
                lt[cl].append((d, t0, sess_seat[s["sid"]], hint))
    P("%-30s %6s %9s %9s %9s %9s" % ("class", "n", "med", "p90", "max", "total_h"))
    lt_rows = []
    for cl in sorted(lt, key=lambda c: -sum(x[0] for x in lt[c]))[:14]:
        d = [x[0] for x in lt[cl]]
        P("%-30s %6d %9s %9s %9s %9.1f" % (cl, len(d), hm(med(d)), hm(pct(d, 90)), hm(max(d)), sum(d) / 3600))
        for d_, t0, seat, hint in sorted(lt[cl], reverse=True)[:3]:
            lt_rows.append([cl, seat, fmt_ts(t0), d_, hint])
        by = collections.Counter()
        for d_, t0, seat, hint in lt[cl]:
            by[seat] += d_
        P("      by seat (hours): " + ", ".join("%s %.1f" % (k, v / 3600) for k, v in by.most_common(5)))
    write_csv(out, "transcript_long_tools_top.csv", ["class", "seat", "at", "seconds", "hint"], lt_rows)
    q("q9", "Tool calls >=30 s grouped by class (Bash patterns: gh run watch, kgate, run-and-wake, sleep, ...; MCP: t3_thread_wait, task_status; foreground Agent)", "scan_transcripts.py long_tools + analyze()", "transcript_long_tools_top.csv")

    # ---------------- pipeline
    P()
    P("== 11. Pipeline lead time for PRs merged in the window that agents opened (T3-linked, source=created)")
    pipe = pipeline(args, snap, prs, tseat, S, E, C, P, out, q, res)

    # ---------------- errors
    P()
    P("== 12. Errors and outages (failed T3 runs)")
    errors(snap, runs, by_thread, tseat, S, E, C, P, out, q, res)

    res["thread_seat_method"] = dict(seat_method)
    with open(os.path.join(out, "time_map_report.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(out, "time_map_summary.json"), "w") as f:
        json.dump(res, f, indent=1, default=str)
    return res


def pipeline(args, snap, prs, tseat, S, E, C, P, out, q, res):
    threads = snap["threads"]
    # PRs linked to threads
    pr_thread = {}
    for tid, th in threads.items():
        for pr in th["prs"]:
            key = (pr["repo"], pr["n"])
            if pr["source"] != "created":
                continue
            old = pr_thread.get(key)
            if old is None or (pr["linkedAt"] or "") < (old[1]["linkedAt"] or ""):
                pr_thread[key] = (tid, pr)
    ghd = prs.get("gh", {})   # (repo#n) -> dict(createdAt, mergedAt, title)
    rows = []
    for key, (tid, pr) in pr_thread.items():
        repo, n = key
        g = ghd.get("%s#%d" % (repo, n)) or {}
        merged = ts(g.get("mergedAt") or pr["mergedAt"])
        if merged is None or not (S <= merged < E):
            continue
        opened = ts(g.get("createdAt")) or ts(pr["linkedAt"])
        th = threads[tid]
        brief = ts(th["created"])
        # review PASS from agent-traces log
        item = "%s#%d" % (repo.split("/")[-1], n)
        pass_first = pass_last = None
        rounds = 0
        fp = os.path.join(REVIEW_DIR, item, "findings.jsonl")
        if os.path.exists(fp):
            for l in open(fp):
                try:
                    e = json.loads(l)
                except ValueError:
                    continue
                if e.get("event") == "round":
                    rounds += 1
                    if str(e.get("verdict")).lower() == "pass":
                        at = ts(e.get("at"))
                        if at is not None and (pass_first is None or at < pass_first):
                            pass_first = at
                        if at is not None and (pass_last is None or at > pass_last):
                            pass_last = at
        # last review PASS before merge
        pass_before = None
        if os.path.exists(fp):
            for l in open(fp):
                try:
                    e = json.loads(l)
                except ValueError:
                    continue
                if e.get("event") == "round" and str(e.get("verdict")).lower() == "pass":
                    at = ts(e.get("at"))
                    if at is not None and at <= merged + 60 and (pass_before is None or at > pass_before):
                        pass_before = at
        rows.append(dict(item=item, tid=tid, seat=tseat.get(tid), brief=brief, opened=opened, passed=pass_before, merged=merged,
                         rounds=rounds, title=(g.get("title") or pr.get("title") or "")[:70], thread_title=th["title"][:50],
                         additions=g.get("additions"), deletions=g.get("deletions")))
    cnts = collections.Counter(k.rsplit("#", 1)[0] for k in ghd)
    P("gh pr list rows per repo (limit 500; a repo at 500 would be truncated): " + ", ".join("%s %d" % kv for kv in cnts.most_common(5)) + (" | TRUNCATED" if any(v >= 500 for v in cnts.values()) else " | none at the limit"))
    P("PRs merged in window with a T3-linked creating thread: %d (complete window: %d)" % (len(rows), sum(1 for r in rows if r["merged"] >= C)))
    # a dedicated task thread = created <=12h before the PR opened. Long-lived threads (leads) have no usable 'first brief'.
    for r in rows:
        r["dedicated"] = bool(r["opened"]) and 0 <= r["opened"] - r["brief"] <= 12 * 3600
    ded = [r for r in rows if r["dedicated"]]
    P("   %d of them were opened by a dedicated task thread (created <=12h before PR open); the rest came from long-lived lead threads where 'first brief' is not defined" % len(ded))

    def seg(rs, a, b, lab, since):
        v = [r[b] - r[a] for r in rs if r[a] and r[b] and r["merged"] >= since and r[b] >= r[a]]
        P("   %-34s n=%3d  median %8s  p90 %8s  max %8s" % (lab, len(v), hm(med(v)), hm(pct(v, 90)), hm(max(v) if v else None)))
        return v

    for label, since in (("full", S), ("complete", C)):
        P("-- window: %s (PR merged in window)" % label)
        P("  dedicated task threads only:")
        seg(ded, "brief", "opened", "first brief -> PR open", since)
        seg(ded, "opened", "passed", "PR open -> last review PASS", since)
        seg(ded, "passed", "merged", "last review PASS -> merge", since)
        seg(ded, "brief", "merged", "first brief -> merge", since)
        P("  all PRs:")
        seg(rows, "opened", "passed", "PR open -> last review PASS", since)
        seg(rows, "passed", "merged", "last review PASS -> merge", since)
        seg(rows, "opened", "merged", "PR open -> merge", since)
        res["pipe_" + label] = dict(n=sum(1 for r in rows if r["merged"] >= since), n_ded=sum(1 for r in ded if r["merged"] >= since),
                                    brief_merge_med=med([r["merged"] - r["brief"] for r in ded if r["merged"] >= since]),
                                    brief_merge_p90=pct([r["merged"] - r["brief"] for r in ded if r["merged"] >= since], 90),
                                    open_merge_med=med([r["merged"] - r["opened"] for r in rows if r["merged"] >= since and r["opened"]]),
                                    open_merge_p90=pct([r["merged"] - r["opened"] for r in rows if r["merged"] >= since and r["opened"]], 90))
    nopass = sum(1 for r in rows if not r["passed"])
    P("PRs with no logged review PASS before merge: %d of %d (no review log, or review not gated)" % (nopass, len(rows)))

    def seginfo(r):
        return dict(brief_to_open=(r["opened"] - r["brief"]) if (r["opened"] and r["dedicated"]) else 0,
                    open_to_pass=(r["passed"] - r["opened"]) if (r["passed"] and r["opened"]) else 0,
                    pass_to_merge=(r["merged"] - r["passed"]) if r["passed"] else 0,
                    open_to_merge_no_pass=(r["merged"] - r["opened"]) if (r["opened"] and not r["passed"]) else 0)

    P("Slowest 10 by first brief -> merge (dedicated task threads), longest segment named:")
    for r in sorted(ded, key=lambda r: -(r["merged"] - r["brief"]))[:10]:
        sg = seginfo(r)
        P("   %-22s brief->merge %7s | brief->open %7s open->PASS %7s PASS->merge %7s | longest: %s | %s" % (
            r["item"], hm(r["merged"] - r["brief"]), hm(sg["brief_to_open"]), hm(sg["open_to_pass"]) if r["passed"] else "n/a", hm(sg["pass_to_merge"]) if r["passed"] else "n/a",
            max(sg, key=lambda k: sg[k]), r["title"][:50]))
    P("Slowest 10 by PR open -> merge (all PRs), longest segment named:")
    for r in sorted([r for r in rows if r["opened"]], key=lambda r: -(r["merged"] - r["opened"]))[:10]:
        sg = seginfo(r)
        P("   %-22s open->merge %7s | open->PASS %7s PASS->merge %7s rounds %d | longest: %s | %s" % (
            r["item"], hm(r["merged"] - r["opened"]), hm(sg["open_to_pass"]) if r["passed"] else "n/a", hm(sg["pass_to_merge"]) if r["passed"] else "n/a", r["rounds"],
            max(sg, key=lambda k: sg[k]), r["title"][:50]))
    csv_rows = []
    for r in sorted(rows, key=lambda r: -(r["merged"] - (r["opened"] or r["merged"]))):
        csv_rows.append([r["item"], r["seat"], int(r["dedicated"]), fmt_ts(r["brief"]), fmt_ts(r["opened"]) if r["opened"] else "", fmt_ts(r["passed"]) if r["passed"] else "", fmt_ts(r["merged"]),
                         r["rounds"], round(r["merged"] - r["opened"]) if r["opened"] else "", r["title"]])
    write_csv(out, "pr_lead_time.csv", ["item", "creating_thread_seat", "dedicated_thread", "thread_created", "pr_open", "last_review_pass", "merged", "review_rounds", "open_to_merge_s", "title"], csv_rows)
    q("q11", "PR lead time per PR merged in window; PRs from T3 thread pullRequests (source=created); PR open/merge from gh pr list --state merged --search merged:>=<start date> --limit 500; review PASS from agent-traces findings.jsonl round events",
      "time_map.py gh stage + pipeline()", "pr_lead_time.csv")
    # merge -> release tag
    rel = prs.get("tags", {})
    for repo, tags in rel.items():
        d = []
        for r in rows:
            if r["item"].startswith(repo + "#"):
                nxt = [t for t in tags if t > r["merged"]]
                if nxt:
                    d.append(min(nxt) - r["merged"])
        if d:
            P("merge -> next release tag, %s: n=%d median %s p90 %s (tag = deploy proxy only for release repos)" % (repo, len(d), hm(med(d)), hm(pct(d, 90))))
    P("merge -> deploy for coordinator/homelab/dotfiles: not recorded anywhere machine-readable that this script reads (deploys are done by hand/leads).")
    return rows


def errors(snap, runs, by_thread, tseat, S, E, C, P, out, q, res):
    threads = snap["threads"]
    failed = [r for r in runs if r["status"] == "failed" and S <= r["rq"] < E]
    fc = [r for r in failed if r["rq"] >= C]
    P("complete window (>=11-12): %d failed of %d requested" % (len(fc), sum(1 for r in runs if C <= r["rq"] < E)))
    cls = collections.Counter()
    ex = {}
    for r in failed:
        e = snap["errors"].get(r["rid"])
        if e:
            k = re.sub(r"[0-9a-f]{8,}|\d+", "#", e[1])[:90]
            k = "%s | %s" % (e[0], k)
        else:
            k = "(no error item)"
        r["ecls"] = k
        cls[k] += 1
        ex.setdefault(k, r)
    P("failed runs in window: %d of %d requested; by cause:" % (len(failed), sum(1 for r in runs if S <= r["rq"] < E)))
    erows = []
    for k, n in cls.most_common(12):
        P("   %5d  %s" % (n, k))
        erows.append([n, k])
    write_csv(out, "failed_runs_by_cause.csv", ["n", "cause"], erows)
    by_seat = collections.Counter(r["seat"] for r in failed)
    P("   by seat: " + ", ".join("%s %d" % kv for kv in by_seat.most_common()))
    # episodes: failures of same cause within 10 minutes of each other
    ev = sorted(failed, key=lambda r: r["rq"])
    eps = []
    for r in ev:
        t = r["cp"] or r["rq"]
        placed = False
        for e in reversed(eps[-6:]):
            if e["cls"] == r["ecls"] and t - e["end"] <= 600:
                e["end"] = max(e["end"], t)
                e["n"] += 1
                e["threads"].add(r["tid"])
                placed = True
                break
        if not placed:
            eps.append(dict(cls=r["ecls"], start=r["rq"], end=t, n=1, threads={r["tid"]}))
    big = [e for e in eps if e["n"] >= 3]
    P("outage-like episodes (>=3 failed runs of one cause within 10-minute gaps): %d" % len(big))
    erows = []
    for e in sorted(big, key=lambda e: -(e["end"] - e["start"]))[:12]:
        P("   %s..%s (%s) %d runs, %d threads | %s" % (fmt_ts(e["start"]), fmt_ts(e["end"]), hm(e["end"] - e["start"]), e["n"], len(e["threads"]), e["cls"][:70]))
    for e in sorted(big, key=lambda e: e["start"]):
        erows.append([fmt_ts(e["start"]), fmt_ts(e["end"]), round(e["end"] - e["start"]), e["n"], len(e["threads"]), e["cls"]])
    write_csv(out, "error_episodes.csv", ["from", "to", "seconds", "failed_runs", "threads", "cause"], erows)
    # time lost: failed run duration, and gap to next run of the same thread
    lost_run = sum((r["cp"] - r["st"]) for r in failed if r["st"] is not None and r["cp"] is not None)
    gaps = []
    for r in failed:
        rs = by_thread[r["tid"]]
        i = rs.index(r)
        if i + 1 < len(rs) and r["cp"] is not None:
            gaps.append(rs[i + 1]["rq"] - r["cp"])
    P("time spent in runs that then failed: %.1f h; gap from a failed run to the thread's next run: median %s p90 %s (n=%d), %d failed runs never got a next run" % (
        lost_run / 3600, hm(med(gaps)), hm(pct(gaps, 90)), len(gaps), len(failed) - len(gaps)))
    # child failed -> parent's next run, only counting runs whose trigger message names the failed child
    pg_any = []
    pg_named = []
    for r in failed:
        th = threads.get(r["tid"]) or {}
        par = th.get("parent")
        if not par or par not in by_thread or r["cp"] is None:
            continue
        nxt = [x for x in by_thread[par] if x["rq"] >= r["cp"]]
        if not nxt:
            continue
        pg_any.append(nxt[0]["rq"] - r["cp"])
        key = r["tid"].split("delegate-task%3A")[-1] if "delegate-task%3A" in r["tid"] else r["tid"].split(":")[-1]
        for x in nxt[:6]:
            mm = snap["msgs"].get(x["umid"])
            if mm and key and key in mm["head"]:
                pg_named.append(x["rq"] - r["cp"])
                break
    pg = pg_named
    P("child failed -> parent's next run (any trigger): n=%d median %s p90 %s" % (len(pg_any), hm(med(pg_any)), hm(pct(pg_any, 90))))
    P("child failed -> a parent run whose trigger names that child, within its next 6 runs: %d of %d failed children; median %s p90 %s" % (
        len(pg_named), len(pg_any), hm(med(pg_named)), hm(pct(pg_named, 90))))
    res["errors"] = dict(failed=len(failed), episodes=len(big), lost_run_h=lost_run / 3600, retry_gap_med=med(gaps), retry_gap_p90=pct(gaps, 90),
                         child_parent_gap_med=med(pg), child_parent_gap_p90=pct(pg, 90), child_parent_n=len(pg), child_any_n=len(pg_any))
    q("q12", "Failed runs: cause text from turn_items type=error (failure.class/message, via failed-error index by thread_id,run_id); episodes; retry gaps", "t3_snapshot.py + errors()", "failed_runs_by_cause.csv, error_episodes.csv")
    # T3 stalls
    sp = os.path.expanduser("~/.t3/userdata/logs/event-loop-stalls.ndjson")
    if os.path.exists(sp):
        n = 0
        tot = 0.0
        for l in open(sp):
            try:
                d = json.loads(l)
            except ValueError:
                continue
            n += 1
        P("T3 event-loop stall log lines: %d (file kept only %s)" % (n, "since its last rotation"))


# ------------------------------------------------------------------ gh stage
def gh_stage(args, out, snap):
    p = os.path.join(out, "prs_raw.json")
    if os.path.exists(p) and not args.fresh:
        return json.load(open(p))
    repos = set()
    for th in snap["threads"].values():
        for pr in th["prs"]:
            if pr["source"] == "created" and pr["mergedAt"] and ts(pr["mergedAt"]) >= ts(iso(args.start)):
                repos.add(pr["repo"])
    gh = {}
    for repo in sorted(repos):
        r = subprocess.run(["gh", "pr", "list", "--repo", repo, "--state", "merged", "--search", "merged:>=%s" % args.start[:10], "--limit", "500",
                            "--json", "number,createdAt,mergedAt,title,additions,deletions"], capture_output=True, text=True)
        if r.returncode != 0:
            print("gh failed for", repo, r.stderr[:100], file=sys.stderr)
            continue
        for d in json.loads(r.stdout):
            gh["%s#%d" % (repo, d["number"])] = d
    tags = {}
    for name in ("loop-engine",):
        d = os.path.expanduser("~/git/" + name)
        if os.path.isdir(d):
            r = subprocess.run(["git", "-C", d, "for-each-ref", "--format=%(creatordate:iso-strict)", "refs/tags"], capture_output=True, text=True)
            tags[name] = sorted(t for t in (ts(x.strip().replace("+00:00", "Z")) if x.strip().endswith("+00:00") else
                                            datetime.fromisoformat(x.strip()).timestamp() for x in r.stdout.splitlines() if x.strip()) if t)
    res = dict(gh=gh, tags=tags, repos=sorted(repos))
    json.dump(res, open(p, "w"))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", default=os.path.join(os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116"), "time-map"))
    ap.add_argument("--fresh", action="store_true", help="redo cached stages")
    args = ap.parse_args()
    args.start, args.end = iso(args.start), iso(args.end)
    os.makedirs(args.out, exist_ok=True)
    t0 = time.time()
    snap_p = os.path.join(args.out, "t3_snapshot.json")
    if args.fresh or not os.path.exists(snap_p):
        load_mod("t3_snapshot").snapshot(args.start, args.end, args.out)
    snap = json.load(open(snap_p))
    scan = load_mod("scan_transcripts")
    tr_p = os.path.join(args.out, "transcripts.json")
    if args.fresh or not os.path.exists(tr_p):
        scan.scan(args.start, args.end, args.out)
    tr = json.load(open(tr_p))
    prs = gh_stage(args, args.out, snap)
    print("stages loaded in %.0fs; window %s .. %s" % (time.time() - t0, args.start, args.end))
    print()
    res = analyze(args, snap, tr, prs, scan)
    with open(os.path.join(args.out, "queries.md"), "w") as f:
        f.write("# queries: every q-id in the report points here\n\n")
        f.write("Rerun everything: `nice -n 10 python3 time_map.py --start %s --end %s --out <dir>` (add --fresh to redo the cached stages: T3 snapshot, transcript scan, gh).\n" % (args.start, args.end))
        f.write("Cached stage files: t3_snapshot.json (t3_snapshot.py), transcripts.json (scan_transcripts.py), prs_raw.json (gh pr list, git tags).\n\n")
        f.write("## Exact commands and SQL\n\n")
        f.write("- T3 DB (read-only, `file:~/.t3/userdata/statev2.sqlite?mode=ro`, PRAGMA query_only=1), t3_snapshot.py:\n")
        f.write("  - `select thread_id,title,created_at,archived_at,deleted_at,payload_json from orchestration_v2_projection_threads`\n")
        f.write("  - `select run_id,thread_id,status,requested_at,completed_at,payload_json from orchestration_v2_projection_runs where requested_at<=:end and (completed_at is null or completed_at>=:start)`\n")
        f.write("  - `select message_id,thread_id,run_id,created_at,json_extract(payload_json,'$.createdBy'),json_extract(payload_json,'$.creationSource'),substr(json_extract(payload_json,'$.text'),1,300) from orchestration_v2_projection_messages where role='user' and created_at>=:start_date`\n")
        f.write("  - `select subagent_id,thread_id,run_id,child_thread_id,origin,status,started_at,completed_at,driver,provider_instance_id from orchestration_v2_projection_subagents where started_at>=:start or completed_at>=:start`\n")
        f.write("  - `select thread_id,payload_json from orchestration_v2_projection_provider_threads`; runtime_requests where created_at>=:start\n")
        f.write("  - per failed run: `select payload_json from orchestration_v2_projection_turn_items where thread_id=? and run_id=? and type='error' and status='failed' order by updated_at desc limit 1` (failure.class, failure.message)\n")
        f.write("- Transcripts: scan_transcripts.py streams every ~/.claude/projects/**/*.jsonl with mtime >= start, dedupes records by uuid, pairs `api-request` timestamp with the last assistant record of the same requestRef (model time) and `tool_use` with `tool_result` (tool time).\n")
        f.write("- GitHub (one call per repo): `gh pr list --repo <repo> --state merged --search 'merged:>=<start date>' --limit 500 --json number,createdAt,mergedAt,title,additions,deletions`; tags: `git -C ~/git/<repo> for-each-ref --format='%(creatordate:iso-strict)' refs/tags` (loop-engine). Review PASS: ~/.local/share/agent-traces/emitted/review/<item>/findings.jsonl round events with verdict pass.\n")
        f.write("- Every table in the report is printed in order in time_map_report.txt (section numbers = q-ids below: 1=q1,q2; 3=q4; 4=q5; 5=q6; 6=q7; 7=q7b; 8=q8; 9=q9; 11=q11; 12=q12).\n\n## Queries\n\n")
        for qid, what, how, outfile in Q:
            f.write("- **%s**: %s\n  - how: %s\n  - output: %s\n" % (qid, what, how, outfile))
    print("\nwrote %s/queries.md; total %.0fs" % (args.out, time.time() - t0))


if __name__ == "__main__":
    main()
