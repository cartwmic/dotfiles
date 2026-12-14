"""Trust 2.2a false-alert journeys (D1 measure), ported from original.sh lines 3427-3774.

Four independent callables, each claiming "false-alert". Each one gets its own scratch
home and runs real watchdog scans on a past clock. Constructed rows (labelled constructed,
#1570) are written just before the scan that may read them, so late evidence arrives late.
Scan keys keep the old prefixes: dlc-, dlg-, far-, fal-.
"""

from dataclasses import dataclass
from functools import partial

from scratch import append_rows, iso, now_ms, write_json

DAY = 86_400_000
SEC = 1000
FIRST = "the first plan-repeat read: nothing before it was read"
GAP = "no plan-repeat read for more than six hours in this day's window"
LIVE = {"w-task": {"thread": {"activeRunId": "scratch-active"}}}
GONE = {"w-task": {"gone": True}}


@dataclass(frozen=True)
class Want:
    """What one scan must report. Item lists are checked even when empty: an empty list is the dedup proof."""

    flagged: int = 0
    new: int = 0
    lflag: int = 0
    rcl: tuple[str, ...] = ()  # repeat flags cleared
    lcl: tuple[str, ...] = ()  # liveness flags cleared
    rfa: tuple[str, ...] = ()  # repeat false alerts
    lfa: tuple[str, ...] = ()  # liveness false alerts
    daily: tuple[dict, ...] = ()  # daily plan-repeat rows, checked key by key
    cohort: dict | None = None  # the day's cohort, where given


@dataclass(frozen=True)
class Tick:
    """One scan. off is seconds from the journey's midnight; its rows are written just before it runs."""

    off: int
    want: Want = Want()
    events: tuple = ()  # (sec, run, item, stage, outcome) change-log rows
    agent: tuple = ()  # (sec, session) agent-check rows
    gates: tuple = ()  # (kind, item, run_id, sec) open-item records
    canned: dict | None = None  # thread state, kept until a later scan writes it


def hm(day, h=0, m=0, s=0):
    """Seconds from the journey's midnight to day h:m:s (day may be negative)."""
    return day * 86_400 + h * 3_600 + m * 60 + s


def fail(run, item, end):
    """A failed run: a checked preparation a minute before its plan-failed end."""
    return [(end - 60, run, item, "prepare-worktree", "checked"), (end, run, item, "end", "plan-failed")]


def fails(names, end1, end2):
    """Each item gets two failed runs, ending at end1 and end2."""
    return [ev for n in names for ev in fail(f"{n}-1", f"item-{n}", end1) + fail(f"{n}-2", f"item-{n}", end2)]


def prep(run, item, at, outcome="created"):
    return [(at, run, item, "prepare-worktree", outcome)]


def done(run, item, at):
    return [(at, run, item, "end", "completed")]


def joined(*groups):
    return tuple(ev for g in groups for ev in g)


def midnight(days_ago):
    """UTC midnight days_ago days before today."""
    return now_ms() // DAY * DAY - days_ago * DAY


def stamp(base, sec):
    return iso(base + sec * SEC)


def seed(s, base, tk):
    """Write one scan's constructed rows, sorted by time. Nothing may be later than the scan."""
    assert all(ev[0] <= tk.off for ev in tk.events), f"a change row is later than the scan at {tk.off}s"
    assert all(sec <= tk.off for sec, _ in tk.agent), f"an agent-check row is later than the scan at {tk.off}s"
    assert all(g[3] <= tk.off for g in tk.gates), f"a gate record is later than the scan at {tk.off}s"
    # Always append, even with no rows: the old driver created the change log on every scan.
    append_rows(s.log, [
        {"workflow": "change", "run": run, "item": item, "t3_run": f"t3-{run}", "stage": stage, "outcome": outcome, "utc": stamp(base, sec)}
        for sec, run, item, stage, outcome in sorted(tk.events)
    ])
    if tk.agent:
        append_rows(s.ops / "agent-check.jsonl", [{"utc": stamp(base, sec), "session": session} for sec, session in tk.agent])
    if tk.gates:
        items = {
            f"{kind}-{item}": {"kind": kind, "runId": run_id, "item": item, "ownerThread": "", "title": f"constructed {kind}", "state": "open", "firstSeen": stamp(base, sec)}
            for kind, item, run_id, sec in tk.gates
        }
        write_json(s.ops / "open-items.json", {"items": items})
    if tk.canned is not None:
        write_json(s.ops / "canned-threads.json", tk.canned)


def check(t, tag, w, *, scan_iso, live_items, cohort_day):
    """The mismatches for one scan, each worded for the reason line."""
    scan, rows, probs = t.scan or {}, t.rows, []
    scalars = (
        ("planRepeatFlagged", w.flagged), ("planRepeatNew", w.new), ("livenessFlagged", w.lflag),
        ("livenessItems", live_items), ("livenessSources", int(live_items > 0)), ("sourceErrors", 0),
    )
    for field, value in scalars:
        if type(scan.get(field)) is not int or scan[field] != value:
            probs.append(f"{tag}: {field} is {scan.get(field)}, want {value}")

    def items(action, outcome):
        return sorted(str(r.get("item")) for r in rows if r.get("action") == action and r.get("outcome") == outcome)

    lists = (
        ("repeat false alerts", items("plan-repeat", "false-alert"), w.rfa),
        ("repeat cleared", items("plan-repeat", "cleared"), w.rcl),
        ("liveness false alerts", items("watchdog-liveness", "false-alert"), w.lfa),
        ("liveness cleared", items("watchdog-liveness", "cleared"), w.lcl),
    )
    for label, got, expected in lists:
        if got != sorted(expected):
            probs.append(f"{tag}: {label} are {got}, want {sorted(expected)}")
    for r in rows:
        if r.get("action") == "plan-repeat" and r.get("outcome") == "false-alert" and (r.get("reason") != "gate-predates-alert" or r.get("scanUtc") != scan_iso):
            probs.append(f"{tag}: a repeat false alert has the wrong reason or scan time")
        if r.get("action") == "watchdog-liveness" and r.get("outcome") == "false-alert" and (not str(r.get("reason", "")).startswith("activity logged before the alert") or r.get("scanUtc") != scan_iso):
            probs.append(f"{tag}: a liveness false alert has the wrong reason or scan time")

    daily = [r for r in rows if r.get("action") == "plan-repeat" and r.get("outcome") == "daily"]
    if len(daily) != len(w.daily):
        probs.append(f"{tag}: {len(daily)} daily rows, want {len(w.daily)}")
    for expected in w.daily:
        hits = [r for r in daily if r.get("day") == expected["day"]]
        if len(hits) != 1:
            probs.append(f"{tag}: no single daily row for {expected['day']}")
            continue
        row = hits[0]
        for key, value in expected.items():
            if key not in row or type(row[key]) is not type(value) or row[key] != value:
                probs.append(f"{tag}: daily {expected['day']} {key} is {row.get(key, '<missing>')!r}, want {value!r}")
        if row.get("scanUtc") != scan_iso:
            probs.append(f"{tag}: daily {expected['day']} has the wrong scan time")

    if w.cohort is not None:
        cohort = (t.saved or {}).get("cohort") or {}
        if any(not k.startswith(cohort_day + "|") for k in cohort):
            probs.append(f"{tag}: the cohort holds entries for another day")
        got = {k: v for k, v in cohort.items() if k.startswith(cohort_day + "|")}
        bad = sorted(k for k in w.cohort if got.get(k) != w.cohort[k])
        if len(got) != len(w.cohort) or bad:
            probs.append(f"{tag}: cohort values differ for {bad or 'none'} ({len(got)} entries, want {len(w.cohort)})")
    return probs


def journey(s, name, prefix, base, ticks, live_items):
    """Seed, scan and check each tick in turn. Problems are collected across all ticks and raised together."""
    assert base % DAY == 0, f"{name}: the base is not a UTC midnight"
    cohort_day = stamp(base, 0)[:10]
    problems = []
    for i, tk in enumerate(ticks):
        seed(s, base, tk)
        t = s.tick(f"{prefix}{i}", ms=base + tk.off * SEC)
        if not t.saved:
            problems.append(f"{name} t{i}: no saved state after the scan")
        problems += check(t, f"{name} t{i}", tk.want, scan_iso=stamp(base, tk.off), live_items=live_items, cohort_day=cohort_day)
    if problems:
        raise AssertionError("; ".join(problems))


def dl_complete(s):
    """Day D is the complete control, its midnight 21 days ago. Warm-up is D-1 23:50; then scans at most five hours ten minutes apart through D+2 00:20."""
    base = midnight(21)
    at = partial(stamp, base)
    d = at(0)[:10]
    s.source("obl", {"items": [{"id": "obl-w", "tasks": ["w-task"]}]})
    cohort = {
        f"{d}|item-ca": f"{at(hm(0, 8))}|{at(hm(0, 18))}",
        f"{d}|item-cb": f"{at(hm(0, 8))}|{at(hm(1, 8))}",
        f"{d}|item-cc": at(hm(0, 8)),
        f"{d}|item-cr": at(hm(0, 8)),
        f"{d}|item-ce": at(hm(0, 13)),
        f"{d}|item-cf": at(hm(0, 13)),
        f"{d}|item-cz": at(hm(0, 18)),
    }
    warm = dict(day=at(hm(-1, 23, 50))[:10], flags=0, prepReached=0, reachedPrep24hShare=None, falseAlerts=0, livenessFalseAlerts=0, complete=False, incompleteReason=FIRST)
    full = dict(day=d, flags=7, prepReached=2, reachedPrep24hShare=0.29, falseAlerts=1, livenessFalseAlerts=1, complete=True, incompleteReason="")
    ticks = [
        Tick(hm(-1, 23, 50), canned=LIVE),
        Tick(hm(0, 5)),
        Tick(hm(0, 8), Want(flagged=4, new=4), events=joined(fails(["ca", "cb", "cc", "cr"], hm(0, 6), hm(0, 7)))),
        Tick(hm(0, 13), Want(flagged=5, new=2, lflag=1, rcl=("item-cr",)), canned=GONE, events=joined(
            done("cr-3", "item-cr", hm(0, 10)),
            fails(["ce"], hm(0, 11), hm(0, 12)),
            fails(["cf"], hm(0, 11, 30), hm(0, 12, 30)),
        )),
        Tick(hm(0, 18), Want(flagged=6, new=2, rcl=("item-ce",), lfa=("obl-w",)), agent=((hm(0, 12, 55), "w-task"),), events=joined(
            prep("ce-d1", "item-ce", hm(0, 14), "checked"),
            prep("ce-d2", "item-ce", hm(0, 15), "no-git-repo"),
            done("ce-4", "item-ce", hm(0, 16)),
            prep("cg-1", "item-cg", hm(0, 14)),
            fails(["cz"], hm(0, 16, 50), hm(0, 17, 50)),
            fail("cr-4", "item-cr", hm(0, 16, 30)),
            fail("cr-5", "item-cr", hm(0, 17, 30)),
        )),
        Tick(hm(0, 23), Want(flagged=4, rcl=("item-ca",), lcl=("obl-w",), rfa=("item-cz",)),
             agent=((hm(0, 22, 58), "w-task"),),
             gates=(("gate", "item-cz", "t3-cz-2", hm(0, 17)),),
             canned=LIVE,
             events=joined(prep("ca-3", "item-ca", hm(0, 18)))),
        Tick(hm(1, 4), Want(flagged=4, daily=(warm,))),
        Tick(hm(1, 8), Want(flagged=4)),
        Tick(hm(1, 13), Want(flagged=1, rcl=("item-cb", "item-cc", "item-cr")), events=joined(
            prep("cb-3", "item-cb", hm(1, 8)),
            prep("cc-3", "item-cc", hm(1, 8, 0, 1)),
            prep("cr-6", "item-cr", hm(1, 9)),
        )),
        Tick(hm(1, 18), Want(flagged=1)),
        Tick(hm(1, 23), Want(flagged=1, cohort=cohort)),
        Tick(hm(2, 0, 10), Want(flagged=1, daily=(full,))),
        Tick(hm(2, 0, 20), Want(flagged=1)),
    ]
    journey(s, "dl-complete", "dlc-t", base, ticks, live_items=1)


def dl_gap(s):
    """Day D2, 25 days ago, then a 39 hour 10 minute gap before its second midnight. The 05:00 scan keeps that gap the only one over six hours."""
    base = midnight(25)
    at = partial(stamp, base)
    d = at(0)[:10]
    prior = at(hm(-1, 23, 50))[:10]
    ticks = [
        Tick(hm(-1, 23, 50)),
        Tick(hm(0, 5)),
        Tick(hm(0, 9), Want(flagged=1, new=1), events=joined(fails(["gx"], hm(0, 7), hm(0, 8)))),
        Tick(hm(2, 0, 10), Want(flagged=1, daily=(
            dict(day=prior, flags=0, prepReached=0, reachedPrep24hShare=None, falseAlerts=0, livenessFalseAlerts=0, complete=False, incompleteReason=FIRST),
            dict(day=d, flags=1, prepReached=0, reachedPrep24hShare=0, falseAlerts=0, livenessFalseAlerts=0, complete=False, incompleteReason=GAP),
        ))),
    ]
    journey(s, "dl-gap", "dlg-t", base, ticks, live_items=0)


def fa_repeat(s):
    """A gate first seen before its alert gives one row, once. A later-only gate, a card, a paused run and a mismatched run id give none."""
    base = midnight(14)
    ticks = [
        Tick(hm(0, 1), Want(flagged=5, new=5), events=joined(fails(["zg", "zl", "zc", "zp", "zm"], 1800, 2400))),
        Tick(hm(0, 2), Want(flagged=3, rfa=("item-zg",)), gates=(
            ("gate", "item-zg", "t3-zg-2", 1200),
            ("gate", "item-zl", "t3-zl-2", 5400),
            ("gate", "item-zm", "t3-zm-9", 1200),
            ("card", "item-zc", "t3-zc-2", 1200),
            ("paused-run", "item-zp", "t3-zp-2", 1200),
        )),
        Tick(hm(0, 2, 10), Want(flagged=3)),
    ]
    journey(s, "fa-repeat", "far-t", base, ticks, live_items=0)


def fa_liveness(s):
    """Activity logged inside the stall window before the alert gives one row. Activity logged after the alert gives none."""
    base = midnight(15)
    s.source("obl", {"items": [{"id": "fa-w", "tasks": ["fa-w-task"]}, {"id": "fa-v", "tasks": ["fa-v-task"]}]})
    ticks = [
        Tick(hm(0, 12), Want(lflag=2), canned={"fa-w-task": {"gone": True}, "fa-v-task": {"gone": True}}),
        Tick(hm(0, 12, 1), Want(lcl=("fa-v", "fa-w"), lfa=("fa-w",)), agent=((hm(0, 11, 58), "fa-w-task"), (hm(0, 12, 0, 30), "fa-v-task"))),
        Tick(hm(0, 12, 2)),
    ]
    journey(s, "fa-liveness", "fal-t", base, ticks, live_items=2)


GROUPS = {
    "dl-complete": (("false-alert",), dl_complete),
    "dl-gap": (("false-alert",), dl_gap),
    "fa-repeat": (("false-alert",), fa_repeat),
    "fa-liveness": (("false-alert",), fa_liveness),
}
