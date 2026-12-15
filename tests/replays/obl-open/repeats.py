"""Watchdog repeat-flag journeys: R3 progress, R4-R5 gates, R6-R9 escalation, gate transfer, five flags, PRL and LW.

Each callable runs on its own scratch server with fresh state. Its ticks run in the order written. Problems are
collected and reported together; a tick that does not settle raises from s.tick.
"""

import json
import re
from datetime import datetime
from pathlib import Path

from scratch import FIXTURES, append_rows, iso, now_ms, read_json, read_rows, write_json

MIN = 60_000
HOUR = 3_600_000
MIB = 1024 * 1024
PASSES = ["pass-00", "pass-01", "pass-02", "pass-03"]


def items(*keys):
    return sorted(f"item-{k}" for k in keys)


FIVE = items("g5-1", "g5-2", "g5-3", "g5-4", "g5-5")
ALL10 = items("be", "ck", "co", "cr", "gc", "ng", "or", "pg", "qf", "sg")


def row(run, item, at, stage, outcome, **extra):
    """One change-workflow log row. An empty item leaves the row unnamed."""
    out = {"workflow": "change", "run": run, "stage": stage, "outcome": outcome, "utc": iso(at)}
    if item:
        out["item"] = item
    out.update(extra)
    return out


def failed(run, item, at):
    return row(run, item, at, "end", "plan-failed")


def expect(probs, ok, why):
    if not ok:
        probs.append(why)


def soft(probs, check, *args):
    """Run a check that raises AssertionError and keep its reason with the others."""
    try:
        check(*args)
    except AssertionError as err:
        probs.append(str(err) or "check failed")


def finish(probs):
    assert not probs, "; ".join(probs)


def count(scan, key):
    """A count field of a scan row, or None when missing. None never equals a number."""
    value = scan.get(key)
    return int(value) if isinstance(value, (int, str)) and str(value).isdigit() else None


def lines_of(t):
    text = t.result.get("details")
    assert isinstance(text, str), "the scan returned no details string"
    return text.splitlines()


def flags_in(lines):
    return sorted(d.split()[1].rstrip(":") for d in lines if d.startswith("plan-repeat "))


def named(texts):
    return sorted({m for text in texts for m in re.findall(r"- item (\S+?);", text)})


def quiet(t, probs, label):
    """No source error, and every detail line is a plan-repeat flag."""
    lines = lines_of(t)
    errs = [d for d in lines if d.startswith("source-error")]
    expect(probs, not errs and t.result.get("sourceErrors") == 0, f"{label}: source errors {errs or t.result.get('sourceErrors')}")
    other = [d for d in lines if not d.startswith("plan-repeat ")]
    expect(probs, not other, f"{label}: {len(other)} detail lines that are not plan-repeat, first: {other[:1]}")


def deliveries(t, kind):
    """Every delivery row of one kind in a tick, whatever its outcome."""
    return [r for r in t.rows if r.get("action") == "watchdog-delivery" and r.get("kind") == kind]


def any_retry(t):
    return any(r.get("action") == "watchdog-delivery" and r.get("attempt") == 2 for r in t.rows)


def escalations(t):
    return [x for x in t.texts if "Watchdog escalation" in x]


def sends_of(s, key):
    """(original, mapped, text) for each send captured in one tick. Original and mapped are the destination."""
    path, out = s.work / f"{key}.sends", []
    if path.is_file():
        for line in path.read_text(encoding="utf8").splitlines():
            if line.strip():
                file, original, mapped = line.split()
                text = Path(file).read_text(encoding="utf8") if Path(file).is_file() else ""
                out.append((original, mapped, text))
    return out


def wf(s):
    """The workflows log the watchdog reads: agent-ops/workflows.jsonl."""
    return s.ops / "workflows.jsonl"


def completed(s, key, probs):
    """The run settled as completed; otherwise its diagnostic says why."""
    status = s.work / f"{key}.status"
    state = status.read_text(encoding="utf8").strip() if status.is_file() else "none"
    if state != "completed":
        diag = s.work / f"{key}.diag"
        why = diag.read_text(encoding="utf8").strip() if diag.is_file() else "no diagnostic"
        probs.append(f"{key}: the run ended {state}, not completed ({why})")


def ms_of(utc):
    return round(datetime.fromisoformat(utc.replace("Z", "+00:00")).timestamp() * 1000)


def historical_passes(now):
    """The four recorded plan-gate passes, kept as recorded: run aliases, no item. Their times move together so the last is two minutes before now."""
    passes = [r for r in read_rows(FIXTURES / "r1-plan-failures.jsonl") if r.get("stage") == "plan-gate"]
    assert [r.get("run") for r in passes] == PASSES and all(r.get("outcome") == "passed-after-revise" for r in passes), (
        f"the fixture's plan-gate rows are {[(r.get('run'), r.get('outcome')) for r in passes]}, want the four passes {PASSES}")
    shift = now - 2 * MIN - max(ms_of(r["utc"]) for r in passes)
    return [{**r, "utc": iso(ms_of(r["utc"]) + shift)} for r in passes]


# ---- R4-R5: gates hold, controls flag, passes raise nothing (two ticks on the real clock).

R4_RUNS = [
    ("r4-gate-A", "item-r4-gate", 0, "end", "plan-failed"),
    ("r4-gate-B", "item-r4-gate", 1, "prepare-worktree", "checked"),
    ("r4-gate-B", "item-r4-gate", 2, "end", "plan-failed"),
    ("r4-ctrl-A", "item-r4-ctrl", 3, "end", "plan-failed"),
    ("r4-ctrl-B", "item-r4-ctrl", 4, "end", "plan-failed"),
    ("r4-card-A", "item-r4-card", 3, "end", "plan-failed"),
    ("r4-card-B", "item-r4-card", 4, "end", "plan-failed"),
    ("r4-paused-A", "item-r4-paused", 3, "end", "plan-failed"),
    ("r4-paused-B", "item-r4-paused", 4, "end", "plan-failed"),
    ("r4-split-1", "item-r4-split-1", 3, "end", "plan-failed"),
    ("r4-split-2", "item-r4-split-2", 3, "end", "plan-failed"),
    ("r4-unknown-A", "", 3, "end", "plan-failed"),
    ("r4-unknown-B", "", 4, "end", "plan-failed"),
]
R4_USAGE = [
    ("r4-ctrl-B", "item-r4-ctrl", "r4-control-t3"),
    ("r4-gate-B", "item-r4-gate", "r4-gate-t3"),
    ("r4-card-B", "item-r4-card", "r4-card-t3"),
    ("r4-paused-B", "item-r4-paused", "r4-paused-t3"),
]


def check_notice(probs, s, t, key, expected):
    """One marked plan-repeat notice to the Coordinator that names exactly the expected items."""
    rows = deliveries(t, "plan-repeat")
    expect(probs, len(rows) == 1, f"{key}: {len(rows)} plan-repeat delivery rows, want one")
    if len(rows) != 1:
        return
    d = rows[0]
    expect(probs, (d.get("outcome"), d.get("attempt"), d.get("destination")) == ("sent", 1, s.coord), f"{key}: repeat notice was not sent once to the Coordinator")
    expect(probs, sorted(d.get("items") or []) == sorted(expected), f"{key}: wrong repeat delivery items {d.get('items')}")
    marked = [(o, m, text) for o, m, text in sends_of(s, key) if "[wd-plan-repeat-" in text]
    expect(probs, len(marked) == 1, f"{key}: {len(marked)} marked repeat notices, want one")
    if len(marked) != 1:
        return
    original, mapped, text = marked[0]
    expect(probs, (original, mapped) == (s.coord, s.coord) and f"[{d.get('marker')}]" in text, f"{key}: missing or misdirected marked repeat notice")
    expect(probs, sorted(re.findall(r"^- item ([^;]+);", text, re.M)) == sorted(expected), f"{key}: notice text differs from its expected item list")
    for item in expected:
        found = [x for x in text.splitlines() if x.startswith(f"- item {item};")]
        ok = len(found) == 1 and "; count 2; reasons plan-failed x2;" in found[0] and "; next action: revise the plan input or the intent" in found[0]
        expect(probs, ok, f"missing count, reasons or next action for {item}")


def r4_r5(s):
    now = now_ms()
    base = now - 15 * MIN
    rows = [row(run, item, base + m * MIN, stage, outcome) for run, item, m, stage, outcome in R4_RUNS]
    rows += [row(run, item, base + 2 * MIN, "usage", "usage", t3_run=t3) for run, item, t3 in R4_USAGE]
    rows += historical_passes(now)
    append_rows(wf(s),rows)
    held = {"items": {
        "gate-r4": {"kind": "gate", "runId": "r4-gate-t3", "firstSeen": iso(now)},
        "gate-r4-nomatch": {"kind": "gate", "runId": "r4-nomatch-t3", "firstSeen": iso(now)},
        "card-r4": {"kind": "card", "runId": "r4-card-t3"},
        "paused-r4": {"kind": "paused-run", "runId": "r4-paused-t3"}}}
    write_json(s.ops / "open-items.json", held)
    t1 = s.tick("r4-1")
    write_json(s.ops / "open-items.json", {"items": {k: v for k, v in held["items"].items() if k != "gate-r4"}})
    t2 = s.tick("r4-2")

    probs = []
    check_notice(probs, s, t1, "r4-1", ["item-r4-ctrl", "item-r4-card", "item-r4-paused"])
    check_notice(probs, s, t2, "r4-2", ["item-r4-gate"])
    x1, x2 = json.dumps(t1.scan), json.dumps(t2.scan)
    expect(probs, count(t1.scan, "planRepeatNew") == 3, f"r4-1 planRepeatNew is {t1.scan.get('planRepeatNew')}, want 3")
    expect(probs, count(t2.scan, "planRepeatNew") == 1, f"r4-2 planRepeatNew is {t2.scan.get('planRepeatNew')}, want 1 (the released gate only)")
    expect(probs, count(t1.scan, "sourceErrors") == 0 and count(t2.scan, "sourceErrors") == 0, "source errors in the repeat scans")
    # r4-1: the held item is quiet; the control, the card and the paused run are flagged; the split and unnamed items are not.
    expect(probs, count(t1.scan, "planRepeatFlagged") == 3, f"r4-1 planRepeatFlagged is {t1.scan.get('planRepeatFlagged')}, want 3 (control, card and paused)")
    expect(probs, "plan-repeat item-r4-ctrl" in x1, "the control item-r4-ctrl was not flagged (a nonmatching gate must not hold)")
    expect(probs, "plan-repeat item-r4-gate" not in x1, "item-r4-gate was flagged despite an open gate on its T3 run")
    expect(probs, x1.count("plan-repeat item-r4-card") == 1, "item-r4-card: want flagged once (an open card is not a hold)")
    expect(probs, x1.count("plan-repeat item-r4-paused") == 1, "item-r4-paused: want flagged once (a paused run is not a hold)")
    expect(probs, "plan-repeat item-r4-split" not in x1, "a split item with one failure each was flagged")
    expect(probs, "plan-repeat run:" not in x1, "an unnamed run was grouped as an item")
    # r4-2: the gate is released and its item is flagged once; nothing else is noticed again.
    expect(probs, count(t2.scan, "planRepeatFlagged") == 4, f"r4-2 planRepeatFlagged is {t2.scan.get('planRepeatFlagged')}, want 4 (control, card, paused and gate)")
    expect(probs, "plan-repeat item-r4-gate" in x2, "item-r4-gate was not flagged after its gate was released")
    # Historical passes: in the log under their aliases, and never flagged or noticed.
    aliases = {r.get("run") for r in read_rows(wf(s))}
    expect(probs, set(PASSES) <= aliases, "the historical plan-gate rows are not in the log under their aliases")
    late = [d for d in lines_of(t1) + lines_of(t2) if d.startswith("plan-repeat ") and "pass-" in d]
    expect(probs, not late, f"a passed-after-revise run was flagged: {late}")
    named_pass = [x for x in t1.texts + t2.texts if "pass-" in x or "run:" in x]
    expect(probs, not named_pass, "a notice names a historical pass run or an unnamed run")
    finish(probs)


# ---- R6-R9 escalation: one notice, the six fields, progress clears, two-hour and ten-hour escalations.

R6_CTRL_LINE = ("- item item-r6-ctrl; count 2; reasons plan-failed x2, churn x1, uncertain x1; latest run r6-ctrl-B; "
                "owner latest-owner; next action: revise the plan input or the intent, or end it; do not start the same run again.")


def r6_escalation(s):
    # Use the same two-hour escalation for B1. The earlier message is real
    # and isolated from the empty-recipient check in the recorded journey.
    prior = s.seed_message(s.main)
    now = now_ms()
    base = now - 5 * MIN
    ctrl, clear = "item-r6-ctrl", "item-r6-clear"
    append_rows(wf(s),[
        row("r6-ctrl-A", ctrl, base, "repair-stop", "uncertain"),
        row("r6-ctrl-A", ctrl, base + 1000, "repair-stop", "uncertain"),
        row("r6-ctrl-A", ctrl, base + 2000, "end", "plan-failed"),
        row("r6-ctrl-A", ctrl, base + 3000, "ask-owner", "run-end-notified", threadId="older-owner"),
        row("r6-ctrl-B", ctrl, base + 60_000, "repair-stop", "churn"),
        row("r6-ctrl-B", ctrl, base + 61_000, "end", "plan-failed"),
        row("r6-ctrl-B", ctrl, base + 62_000, "ask-owner", "run-end-notified", threadId="latest-owner"),
        row("r6-clear-A", clear, base + 120_000, "end", "plan-failed"),
        row("r6-clear-B", clear, base + 180_000, "end", "plan-failed"),
    ])
    probs = []

    ta = s.tick("r6-a")
    texts = ta.texts
    ctrl_notes = [x for x in texts if f"- item {ctrl};" in x]
    expect(probs, f"plan-repeat {ctrl}" in json.dumps(ta.scan), f"{ctrl} was not flagged")
    soft(probs, ta.acked)
    expect(probs, named(texts) == sorted([clear, ctrl]), f"the notices name {named(texts)}, want only the two seeded items")
    expect(probs, len(ta.sent("plan-repeat", 1)) == 1, f"{len(ta.sent('plan-repeat', 1))} first plan-repeat sends, want 1")
    expect(probs, not ta.sent("plan-repeat", 2), "a plan-repeat retry was sent, want none")
    expect(probs, len(ctrl_notes) == 1, f"{len(ctrl_notes)} notices name {ctrl}, want 1")
    if ctrl_notes:
        line = [x for x in ctrl_notes[0].splitlines() if f"- item {ctrl};" in x][0]
        expect(probs, line.startswith(R6_CTRL_LINE), "the six notice fields do not match the failed runs")

    tb = s.tick("r6-b")
    expect(probs, not [x for x in tb.texts if f"- item {ctrl};" in x], f"a second notice for {ctrl} with no change")
    expect(probs, f"plan-repeat {ctrl}" in json.dumps(tb.scan), f"{ctrl} cleared with no progress (ack must not clear)")

    append_rows(wf(s),[row("r6-clear-B", clear, now_ms(), "prepare-worktree", "created")])
    tc = s.tick("r6-c")
    cleared = [r for r in tc.rows if r.get("action") == "plan-repeat" and r.get("outcome") == "cleared" and r.get("item") == clear]
    expect(probs, cleared, f"no cleared row for {clear} after its latest run progressed")
    expect(probs, f"plan-repeat {clear}" not in json.dumps(tc.scan), f"{clear} is still flagged after progress")
    expect(probs, f"plan-repeat {ctrl}" in json.dumps(tc.scan), f"{ctrl} cleared by an unrelated item's progress")

    td = s.tick("r6-d", ms=now_ms() + 2 * HOUR + MIN)
    esc = escalations(td)
    if len(esc) != 1:
        probs.append(f"{len(esc)} Main escalations two hours on, want 1")
    elif ctrl not in esc[0] or "flags unresolved for two hours or more" not in esc[0]:
        probs.append(f"the Main escalation does not name {ctrl} for the two-hour reason")
    expect(probs, len(td.sent("main-escalation", 1)) == 1, f"{len(td.sent('main-escalation', 1))} first Main escalation sends, want 1")
    expect(probs, not td.sent("main-escalation", 2), "a Main escalation retry was sent, want none")

    te = s.tick("r6-e", ms=now_ms() + 2 * HOUR + 11 * MIN)
    named_ctrl = [x for x in te.texts if "Watchdog escalation" in x and ctrl in x]
    retries = te.sent("main-escalation", 2)
    expect(probs, len(named_ctrl) <= len(retries), f"a second Main escalation (first send) names {ctrl}")
    expect(probs, not retries, f"{len(retries)} Main escalation retries in R6-E, want none (no fault is injected)")
    sent, = td.sent("main-escalation")
    marker = sent["marker"]
    assert marker and sent["items"] == [ctrl], "wrong Main escalation"
    confirmed, = [r for r in te.rows if r.get("action") == "watchdog-readback" and r.get("marker") == marker]
    saved, = [d for d in te.saved["deliveries"] if d.get("marker") == marker]
    for receipt in (sent, confirmed, saved):
        assert (receipt["kind"], receipt["anchor"], receipt["attempt"]) == ("main-escalation", "anchor", 1)
    assert sent["destination"] == confirmed["destination"] == saved["dest"] == s.main
    assert confirmed["outcome"] == saved["outcome"] == "confirmed"
    s.cli_read(s.main_real, 50, prior, marker)
    finish(probs)


# ---- Gate transfer: a gate holds an item, a late gate does not, a released gate escalates, and the switch works.

def x_gate(x1):
    """Gate F was first seen four hours before X1; gate G thirty seconds after it."""
    return {"items": {
        "gate-r6f": {"kind": "gate", "runId": "r6f-t3", "firstSeen": iso(x1 - 4 * HOUR)},
        "gate-r6g": {"kind": "gate", "runId": "r6g-t3", "firstSeen": iso(x1 + 30_000)},
    }}


def r6_transfer(s):
    now = now_ms()
    x_base = now - HOUR
    x1, x2, x3 = x_base + MIN, x_base + 2 * MIN, x_base + 2 * HOUR + 2 * MIN
    x4 = x_base + 4 * HOUR
    x5 = x4 + 5 * MIN
    x_off, x_on = x5 + MIN, x5 + 2 * MIN
    x_on2 = x_on + 2 * HOUR + MIN
    F, G, OFF = "item-r6f", "item-r6g", "item-r6off"
    base = x1 - 2 * HOUR - 15 * MIN
    append_rows(wf(s),[
        failed("r6f-A", F, base),
        failed("r6f-B", F, base + MIN),
        failed("r6g-A", G, base + 2 * MIN),
        failed("r6g-B", G, base + 3 * MIN),
        row("r6f-B", F, base + MIN, "usage", "usage", t3_run="r6f-t3"),
        row("r6g-B", G, base + 3 * MIN, "usage", "usage", t3_run="r6g-t3"),
    ])
    t = {"x1": s.tick("x1", ms=x1)}
    write_json(s.ops / "open-items.json", x_gate(x1))
    t["x2"] = s.tick("x2", ms=x2)
    t["x3"] = s.tick("x3", ms=x3)
    t["x4"] = s.tick("x4", ms=x4)
    # Run C is written after X4: its open gate is the only one at X5, so gates A and G close here.
    append_rows(wf(s),[row("r6f-C", F, x5 - MIN, "usage", "usage", t3_run="r6f-t3c")])
    write_json(s.ops / "open-items.json", {"items": {"gate-r6f-c": {"kind": "gate", "runId": "r6f-t3c", "firstSeen": iso(x5 - MIN)}}})
    t["x5"] = s.tick("x5", ms=x5)
    append_rows(wf(s),[failed("r6off-A", OFF, x_off - 4 * MIN), failed("r6off-B", OFF, x_off - 3 * MIN)])
    s.switch("PLAN_REPEAT", 0)
    t["xoff"] = s.tick("xoff", ms=x_off)
    s.switch("PLAN_REPEAT", 1)
    (s.ops / "open-items.json").unlink(missing_ok=True)  # gate C closes: F is released at this tick
    t["xon"] = s.tick("xon", ms=x_on)
    t["xon2"] = s.tick("xon2", ms=x_on2)

    probs = []
    want = {"x1": 2, "x2": 0, "x3": 0, "x4": 0, "x5": 1, "xoff": 0, "xon": 3, "xon2": 3}
    for k, n in want.items():
        expect(probs, t[k].result.get("planRepeatFlagged") == n and t[k].result.get("sourceErrors") == 0, f"{k}: expected {n} standing and no source errors")

    def flagged(k, item):
        return f"plan-repeat {item}" in json.dumps(t[k].scan)

    def fa(k, item):
        return [r for r in t[k].rows if r.get("outcome") == "false-alert" and r.get("item") == item and r.get("reason") == "gate-predates-alert"]

    def notes(k, item):
        return [x for x in t[k].texts if f"- item {item};" in x]

    def names_in(text):
        return [it for it in (F, G, OFF) if it in text]

    expect(probs, flagged("x1", F) and flagged("x1", G), "x1: a held item is not flagged")
    expect(probs, any(f"- item {F};" in x and f"- item {G};" in x for x in t["x1"].texts), "x1: no notice names both items")
    soft(probs, t["x1"].acked)
    for k in ("x2", "x3", "x4"):
        expect(probs, not flagged(k, F) and not flagged(k, G), f"{k}: a held item is counted as flagged")
        expect(probs, not any(F in x or G in x for x in escalations(t[k])), f"{k}: an escalation names a held item")
        expect(probs, not notes(k, F) and not notes(k, G), f"{k}: a notice named a held item")
    expect(probs, len(fa("x2", F)) == 1, f"x2: want one gate-predates-alert false alert for {F}, got {len(fa('x2', F))}")
    expect(probs, not fa("x2", G), f"x2: {G} has a false alert, but its gate was first seen after its alert")
    expect(probs, not fa("x3", F) and not fa("x3", G) and not fa("x4", F) and not fa("x4", G), "x3-x4: a second false alert")
    runs = t["x4"].saved.get("repeatRuns") or {}
    expect(probs, "r6f-t3" in (runs.get(F) or []), f"x4: the saved run ids of {F} lost its gate id")
    expect(probs, "r6g-t3" in (runs.get(G) or []), f"x4: the saved run ids of {G} lost its gate id")
    due = {"x5": G, "xon": F, "xon2": OFF}
    for k in want:
        sends = escalations(t[k])
        expect(probs, len(sends) == int(k in due) and all(names_in(x) == [due.get(k)] for x in sends), f"{k}: wrong escalation timing or items")
    g_esc = [x for x in escalations(t["x5"]) if G in x]
    expect(probs, len(g_esc) == 1, f"x5: want one escalation naming the released {G}, got {len(g_esc)}")
    expect(probs, not any(F in x for x in escalations(t["x5"])), f"x5: an escalation names {F}, which run r6f-C's open gate must hold")
    expect(probs, not notes("x5", F) and not notes("x5", G), "x5: a notice named a released item with no new flag")
    expect(probs, sum(len(fa(k, F)) for k in want) == 1, f"the gate-predates-alert false alert for {F} was not written exactly once")
    expect(probs, not flagged("xoff", OFF), f"xoff: {OFF} flagged with the repeat switch off")
    expect(probs, not any(OFF in x for x in t["xoff"].texts), f"xoff: a notice or escalation named {OFF} with the repeat switch off")
    expect(probs, flagged("xon", OFF), f"xon: {OFF} not flagged after the switch was restored")
    expect(probs, len(notes("xon", OFF)) == 1, f"xon: {OFF} is not named exactly once after the switch was restored")
    esc_f = [x for x in escalations(t["xon"]) if F in x]
    expect(probs, len(esc_f) == 1, f"xon: want one escalation naming {F} once gate C closed, got {len(esc_f)}")
    expect(probs, not notes("xon", F), f"xon: a notice named {F} with no new count")
    esc2 = [x for x in escalations(t["xon2"]) if OFF in x]
    expect(probs, len(esc2) == 1, f"xon2: want one escalation naming {OFF} two hours after it was flagged, got {len(esc2)}")
    expect(probs, not notes("xon2", OFF), f"xon2: a notice named {OFF} again with no change")
    finish(probs)


# ---- Five flags: four flags, then a fifth that escalates once; a ten-minute cadence with the failure aged out at 20 minutes.

def r6_five(s):
    t0 = now_ms() - 3 * HOUR
    append_rows(wf(s),[failed(f"g5-{n}-A", f"item-g5-{n}", t0 - 30 * MIN) for n in range(1, 5)]
                + [failed(f"g5-{n}-B", f"item-g5-{n}", t0 - 20 * MIN) for n in range(1, 5)]
                + [failed("g5-5-A", "item-g5-5", t0 - 60 * MIN)])
    probs = []

    g1 = s.tick("g5-1", ms=t0)
    lines1 = lines_of(g1)
    expect(probs, flags_in(lines1) == FIVE[:4] and g1.result.get("planRepeatFlagged") == 4, f"g5-1: want four flags, got {', '.join(flags_in(lines1))}")
    expect(probs, named(g1.texts) == FIVE[:4], f"g5-1: the notices name {named(g1.texts)}, want the four flagged items")
    expect(probs, len(g1.sent("plan-repeat")) == 1, f"g5-1: {len(g1.sent('plan-repeat'))} plan-repeat notices, want 1")
    expect(probs, not deliveries(g1, "main-escalation") and not any("Watchdog escalation:" in x for x in g1.texts), "g5-1: an escalation before five flags stand")
    rm1 = g1.saved.get("repeatMain") or {}
    expect(probs, bool(g1.saved), "g5-1: no saved repeat state")
    expect(probs, "__together" not in rm1 and not any(k in rm1 for k in FIVE), "g5-1: the saved state marks an escalation before five flags stand")
    quiet(g1, probs, "g5-1")

    # The fifth item's second failure is five minutes old at the ten-minute tick: one routine detail, one new flag, candidate count two.
    append_rows(wf(s),[failed("g5-5-B", "item-g5-5", t0 + 5 * MIN)])
    g2 = s.tick("g5-2", ms=t0 + 10 * MIN)
    g2.acked()
    lines2 = lines_of(g2)
    routine = [d for d in lines2 if not d.startswith("plan-repeat ")]
    expect(probs, flags_in(lines2) == FIVE and g2.result.get("planRepeatFlagged") == 5, f"g5-2: want five flags, got {', '.join(flags_in(lines2))}")
    expect(probs, routine == ["change end plan-failed"], f"g5-2: routine details {routine}, want exactly one 'change end plan-failed' (the five-minute-old failure)")
    expect(probs, count(g2.scan, "planRepeatNew") == 1, f"g5-2: planRepeatNew is {g2.scan.get('planRepeatNew')}, want 1")
    expect(probs, count(g2.scan, "workflowFailures") == 1, f"g5-2: workflowFailures is {g2.scan.get('workflowFailures')}, want 1")
    expect(probs, count(g2.scan, "candidateCount") == 2, f"g5-2: candidateCount is {g2.scan.get('candidateCount')}, want 2")
    expect(probs, g2.result.get("sourceErrors") == 0 and not any(d.startswith("source-error") for d in lines2), "g5-2: source errors in the scan")
    expect(probs, named(g2.texts) == ["item-g5-5"], f"g5-2: the notices name {named(g2.texts)}, want only the fifth item")
    expect(probs, len(g2.sent("plan-repeat")) == 1, f"g5-2: {len(g2.sent('plan-repeat'))} plan-repeat notices, want 1")
    esc2 = [x for x in g2.texts if "Watchdog escalation:" in x]
    if len(esc2) != 1:
        probs.append(f"g5-2: {len(esc2)} Main escalations, want 1")
    else:
        expect(probs, "5 flags stand together" in esc2[0], "g5-2: the escalation does not give the reason 5 flags stand together")
        for k in FIVE:
            expect(probs, f"{k} (repeated plan failures)" in esc2[0], f"g5-2: the escalation does not name {k}")
    first = g2.sent("main-escalation", 1)
    expect(probs, len(first) == 1, f"g5-2: {len(first)} first Main escalation sends, want 1")
    expect(probs, not g2.sent("main-escalation", 2), "g5-2: a Main escalation retry was sent, want none")
    expect(probs, bool(first) and first[0].get("destination") == s.main, "g5-2: the escalation was not sent to the Main public id")
    rm2 = g2.saved.get("repeatMain") or {}
    expect(probs, "__together" in rm2 and all(k in rm2 for k in FIVE), "g5-2: the saved state does not mark all five as escalated")
    marker = first[0].get("marker") if first else ""

    # The twenty-minute check: the receipt is read back once, nothing is sent, and the failure has aged out.
    g3 = s.tick("g5-3", ms=t0 + 20 * MIN)
    lines3 = lines_of(g3)
    expect(probs, flags_in(lines3) == FIVE and g3.result.get("planRepeatFlagged") == 5, "g5-3: five flags did not stand")
    conf = [r for r in g3.rows if r.get("action") == "watchdog-readback" and r.get("kind") == "main-escalation" and r.get("outcome") == "confirmed"]
    expect(probs, len(conf) == 1, f"g5-3: the Main escalation was read back {len(conf)} times, want 1")
    bad = [r for r in g3.rows if r.get("action") == "watchdog-readback" and r.get("kind") == "main-escalation" and r.get("outcome") in ("readback-failed", "receipt-unconfirmed")]
    expect(probs, not bad, "g5-3: the Main escalation read-back failed")
    expect(probs, not deliveries(g3, "main-escalation") and not deliveries(g3, "plan-repeat"), "g5-3: a notice or escalation with no change")
    expect(probs, not any("Watchdog escalation:" in x for x in g3.texts), "g5-3: an escalation text was sent with no change")
    expect(probs, count(g3.scan, "workflowFailures") == 0, f"g5-3: workflowFailures is {g3.scan.get('workflowFailures')}, want 0 (the five-minute failure has aged out)")
    quiet(g3, probs, "g5-3")
    if not marker:
        probs.append("no marker for the escalation")
    else:
        soft(probs, s.cli_read, s.main_real, 50, marker)

    # Two and a half hours on: no escalation, no notice, no retry.
    g4 = s.tick("g5-4", ms=t0 + 150 * MIN)
    lines4 = lines_of(g4)
    expect(probs, flags_in(lines4) == FIVE and g4.result.get("planRepeatFlagged") == 5, "g5-4: five flags did not stand")
    expect(probs, not deliveries(g4, "main-escalation") and not deliveries(g4, "plan-repeat"), "g5-4: a notice or escalation two and a half hours on, with no change")
    expect(probs, not any("Watchdog escalation:" in x for x in g4.texts), "g5-4: a second escalation two and a half hours on")
    quiet(g4, probs, "g5-4")
    for label, t in (("g5-1", g1), ("g5-2", g2), ("g5-3", g3), ("g5-4", g4)):
        expect(probs, not any_retry(t), f"{label}: a delivery retry (attempt 2) was sent")
    finish(probs)


# ---- PRL: a denied log read raises one plan-repeat-log error and an acked alert; the restored tick is clean.

def r6_prl(s):
    t0 = now_ms() - 2 * HOUR
    append_rows(wf(s),[failed("prl-1-A", "item-prl-1", t0 - 30 * MIN), failed("prl-1-B", "item-prl-1", t0 - 20 * MIN)])
    probs = []
    p1 = s.tick("prl-1", ms=t0)
    expect(probs, flags_in(lines_of(p1)) == ["item-prl-1"] and p1.result.get("planRepeatFlagged") == 1, f"prl-1: want item-prl-1 flagged, got {', '.join(flags_in(lines_of(p1)))}")
    quiet(p1, probs, "prl-1")

    pd = s.tick("prl-denied", ms=t0 + 10 * MIN, deny=True)
    deny = s.work / "prl-denied.deny.json"
    lock = read_json(deny) if deny.is_file() else {}
    expect(probs, bool(lock), "prl-denied: no record of the lock on the log")
    expect(probs, str(lock.get("read_during", "")).startswith("refused"), f"prl-denied: a read of the log under mode 0200 was not refused ({lock.get('read_during')}), so the denied read is not shown")
    expect(probs, lock.get("mode_during") == "200", "prl-denied: the log was not mode 0200 during the tick")
    expect(probs, lock.get("restored") is True, "prl-denied: the log mode was not put back")
    lines = lines_of(pd)
    errs = [d for d in lines if d.startswith("source-error plan-repeat-log:")]
    expect(probs, len(errs) == 1 and "EACCES" in errs[0], f"prl-denied: want one plan-repeat-log source error naming EACCES, got {len(errs)}")
    expect(probs, pd.result.get("sourceErrors") == 1, f"prl-denied: sourceErrors is {pd.result.get('sourceErrors')}, want 1")
    expect(probs, not any(d.startswith("source-error log-window") for d in lines), "prl-denied: a log-window error as well")
    expect(probs, pd.result.get("planRepeatFlagged") == 1, "prl-denied: the saved flag did not stand through the error")
    soft(probs, pd.acked)
    completed(s, "prl-denied", probs)

    p2 = s.tick("prl-2", ms=t0 + 20 * MIN)
    expect(probs, flags_in(lines_of(p2)) == ["item-prl-1"] and p2.result.get("planRepeatFlagged") == 1, f"prl-2: want item-prl-1 still flagged after the restore, got {', '.join(flags_in(lines_of(p2)))}")
    quiet(p2, probs, "prl-2")
    finish(probs)


# ---- LW: over 64 MiB of recent neutral rows, the scan names a log-window error and raises an acked alert.

def r6_lw(s):
    t0 = now_ms() - HOUR
    since = t0 - 6 * HOUR
    pad = "x" * 80
    seed = {"bytes": 0, "older": 0}

    def neutral():
        i = 0
        while seed["bytes"] < 66 * MIB:
            at = t0 - (1 + i % 60) * MIN  # neutral rows: no workflow, action or outcome that a check counts
            r = {"workflow": "pad", "action": "pad", "outcome": "pad", "utc": iso(at), "pad": pad, "n": i}
            seed["bytes"] += len(json.dumps(r)) + 1
            seed["older"] += at < since
            yield r
            i += 1

    append_rows(wf(s), neutral())
    probs = []
    size = wf(s).stat().st_size
    expect(probs, size > 64 * MIB, f"lw: the log is {size} bytes, want over 64 MiB")
    expect(probs, seed["older"] == 0, f"lw: {seed['older']} neutral rows are older than the window")
    lw = s.tick("lw", ms=t0)
    lines = lines_of(lw)
    errs = [d for d in lines if d.startswith("source-error log-window:")]
    expect(probs, len(errs) == 1, f"lw: want one log-window source error, got {len(errs)}")
    expect(probs, not any(d.startswith("source-error plan-repeat-log") for d in lines), "lw: a plan-repeat-log error as well")
    expect(probs, lw.result.get("sourceErrors") == 1, f"lw: sourceErrors is {lw.result.get('sourceErrors')}, want 1")
    soft(probs, lw.acked)
    finish(probs)


# ---- R3 progress: a repeat flag clears on latest-run progress only; gates hold and release; the aged gate stays saved.

R3_GATES = {"sg": ("t3-sg-2", 3660), "eg": ("t3-eg-2", 4050), "pg": ("t3-pg-2", 5450)}
R3_OPEN = {"a": [], "b": ["sg", "eg"], "c": ["sg", "pg"], "d": ["sg", "pg"], "e": ["sg", "pg"]}
R3_TICKS = [("a", 3600), ("b", 5400), ("c", 7200), ("d", 7800), ("e", 25200)]
R3_SPEC = {
    "a": {"flagged": 10, "new": 10, "sends": [ALL10], "escalations": [ALL10], "cleared": [], "repeat": ALL10, "texts": [], "absent": []},
    "b": {"flagged": 4, "new": 0, "sends": [], "escalations": [], "cleared": items("be", "co", "cr", "pg", "qf"), "repeat": items("ck", "gc", "ng", "or", "sg"), "texts": [], "absent": []},
    "c": {"flagged": 6, "new": 2, "sends": [items("eg", "pg")], "escalations": [items("eg", "pg")], "cleared": [], "repeat": items("ck", "eg", "gc", "ng", "or", "pg", "sg"), "texts": ["- item item-eg; count 2;", "- item item-pg; count 2;"], "absent": []},
    "d": {"flagged": 7, "new": 1, "sends": [items("qf")], "escalations": [], "cleared": [], "repeat": items("ck", "eg", "gc", "ng", "or", "pg", "qf", "sg"), "texts": ["- item item-qf; count 2;"], "absent": []},
    "e": {"flagged": 7, "new": 1, "sends": [items("gc")], "escalations": [items("qf")], "cleared": [], "repeat": items("ck", "eg", "gc", "ng", "or", "pg", "qf", "sg"), "texts": ["- item item-gc; count 3;"], "absent": ["item-sg"]},
}


def r3_rows():
    """(phase, run, seconds from the base, stage, outcome). Each failed run has its own end row."""
    rows = []

    def failure(phase, run, start, end, prep="checked"):
        rows.extend([(phase, run, start, "prepare-worktree", prep), (phase, run, end, "end", "plan-failed")])

    for i, item in enumerate(("cr", "be", "co", "ck", "ng", "or", "qf", "pg", "sg", "gc")):
        start = 60 + 240 * i
        prep = "no-git-repo" if item == "ng" else "checked"
        failure("a", f"{item}-1", start, start + (160 if item == "or" else 60), prep)
        failure("a", f"{item}-2", start + 120, start + 180, prep)
    rows += [
        ("a", "or-1", 1400, "prepare-worktree", "created"),  # an older run, after or-2 started
        ("b", "cr-3", 3780, "prepare-worktree", "created"),
        ("b", "be-3", 3800, "prepare-worktree", "branch-exists"),
        ("b", "co-3", 3820, "prepare-worktree", "checked"),
        ("b", "co-3", 3840, "end", "completed"),
        ("b", "qf-3", 3860, "prepare-worktree", "created"),
        ("b", "pg-3", 3880, "prepare-worktree", "created"),
        ("b", "ck-3", 3900, "prepare-worktree", "checked"),
        ("b", "ng-3", 3920, "prepare-worktree", "no-git-repo"),
    ]
    failure("b", "eg-1", 3940, 4000)
    failure("b", "eg-2", 4020, 4080)
    failure("c", "qf-4", 5500, 5560)
    failure("c", "pg-4", 5600, 5660)
    failure("c", "pg-5", 5700, 5760)
    failure("d", "qf-5", 7300, 7360)
    for item, start in (("sg", 21000), ("gc", 21400)):
        for i in range(3):
            failure("e", f"{item}-{3 + i}", start + 120 * i, start + 120 * i + 60)
    return rows


def r3_check(probs, s, t, phase):
    spec, key = R3_SPEC[phase], f"r3x-{phase}"
    expect(probs, count(t.scan, "planRepeatFlagged") == spec["flagged"], f"{phase}: planRepeatFlagged is {t.scan.get('planRepeatFlagged')}, want {spec['flagged']}")
    expect(probs, count(t.scan, "planRepeatNew") == spec["new"], f"{phase}: planRepeatNew is {t.scan.get('planRepeatNew')}, want {spec['new']}")
    sends = sends_of(s, key)
    for kind, dest, actual, pattern, expected in (
        ("plan-repeat", s.coord, s.coord, r"- item (item-[a-z]+);", spec["sends"]),
        ("main-escalation", s.main, s.main_real, r"(item-[a-z]+) \(repeated plan failures\)", spec["escalations"]),
    ):
        rows = deliveries(t, kind)
        got = [sorted(d.get("items") or []) for d in rows]
        expect(probs, got == expected, f"{phase}: {kind} items {got}, want {expected}")
        captures = [(o, m, text) for o, m, text in sends if f"[wd-{kind}-" in text]
        expect(probs, len(captures) == len(expected), f"{phase}: {kind} captures {len(captures)}, want {len(expected)}")
        for d in rows:
            expect(probs, (d.get("outcome"), d.get("attempt"), d.get("destination")) == ("sent", 1, dest), f"{phase}: {kind} not sent once to its own destination")
            hits = [text for o, m, text in captures if (o, m) == (dest, actual) and f"[{d.get('marker')}]" in text]
            if len(hits) != 1 or sorted(re.findall(pattern, hits[0])) != sorted(d.get("items") or []):
                probs.append(f"{phase}: {kind} capture differs from its marked delivery")
            elif kind == "plan-repeat":
                for want in spec["texts"]:
                    expect(probs, want in hits[0], f"{phase}: a plan-repeat notice lacks {want}")
                for name in spec["absent"]:
                    expect(probs, name not in hits[0], f"{phase}: a plan-repeat notice names {name}")
    cleared = sorted(str(r.get("item")) for r in t.rows if r.get("action") == "plan-repeat" and r.get("outcome") == "cleared")
    expect(probs, cleared == spec["cleared"], f"{phase}: cleared rows are {cleared}, want {spec['cleared']}")
    repeat, runs, since = t.saved.get("repeat") or {}, t.saved.get("repeatRuns") or {}, t.saved.get("repeatSince") or {}
    expect(probs, sorted(repeat) == spec["repeat"], f"{phase}: saved flags are {sorted(repeat)}, want {spec['repeat']}")
    expect(probs, not [r for r in t.rows if r.get("action") == "plan-repeat" and r.get("outcome") == "false-alert"], f"{phase}: false-alert row(s), want none")
    if phase == "a":
        expect(probs, "t3-sg-2" in (runs.get("item-sg") or []), "item-sg does not save its gated run id t3-sg-2")
    if phase == "b":
        for name, table in (("repeat", repeat), ("repeatSince", since), ("repeatRuns", runs)):
            expect(probs, "item-eg" not in table, f"item-eg is saved in {name} while its gate holds it")
    if phase == "c":
        expect(probs, sorted(runs.get("item-pg") or []) == ["t3-pg-4", "t3-pg-5"], f"item-pg saves {sorted(runs.get('item-pg') or [])}, want its new episode's two runs only")
        expect(probs, sorted(runs.get("item-eg") or []) == ["t3-eg-1", "t3-eg-2"], f"item-eg saves {sorted(runs.get('item-eg') or [])}, want t3-eg-1 and t3-eg-2")
    if phase == "e":
        expect(probs, "t3-sg-2" in (runs.get("item-sg") or []), "the aged gate id t3-sg-2 was dropped from item-sg")


def r3_progress(s):
    t0 = ((now_ms() - 8 * HOUR) // MIN) * MIN
    rows = r3_rows()
    probs = []
    for phase, sec in R3_TICKS:
        seeded = [r for r in rows if r[0] == phase]
        seeded.sort(key=lambda r: r[2])
        append_rows(wf(s),[{"workflow": "change", "run": run, "item": "item-" + run.rsplit("-", 1)[0], "t3_run": "t3-" + run,
                             "stage": stage, "outcome": outcome, "utc": iso(t0 + at * 1000)} for _, run, at, stage, outcome in seeded])
        gates = {"items": {"gate-" + k: {"kind": "gate", "runId": R3_GATES[k][0], "item": "item-" + k, "ownerThread": "", "title": "constructed gate",
                                         "state": "open", "firstSeen": iso(t0 + R3_GATES[k][1] * 1000)} for k in R3_OPEN[phase]}}
        write_json(s.ops / "open-items.json", gates)
        t = s.tick(f"r3x-{phase}", ms=t0 + sec * 1000)
        completed(s, f"r3x-{phase}", probs)
        r3_check(probs, s, t, phase)
    finish(probs)


GROUPS = {
    "r4-r5-gates": (("R4-R5", "R1-R2"), r4_r5),
    "r6-escalation": (("R6-R9", "B1-main-receipt"), r6_escalation),
    "r6-gate-transfer": (("R6-R9",), r6_transfer),
    "r6-five-flags": (("R6-R9",), r6_five),
    "r6-prl": (("R6-R9",), r6_prl),
    "r6-lw": (("R6-R9",), r6_lw),
    "r3-progress": (("R3",), r3_progress),
}
