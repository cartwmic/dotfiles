"""Watchdog liveness journeys: L1, D1 (L1 evidence), L1-ledger and L2-L3, W1, L4, L5, L6-L9 and L7.

Each callable gets its own scratch home. Constructed inputs use the shapes the shell journeys wrote,
so the watchdog reads the same stubs, ledger rows and activity lines. A failed check raises
AssertionError with every problem it found.
"""

import datetime as dt
import json
import re
import shlex

from scratch import append_rows, now_ms, read_rows, write_json

UTC = dt.timezone.utc
MIN = 60_000
HOUR = 60 * MIN
DEC13 = dt.datetime(2026, 12, 13, tzinfo=UTC)
DEC13_1740 = dt.datetime(2026, 12, 13, 17, 40, tzinfo=UTC)

L1_ITEMS = ("l1-pi-item", "l1-cursor-item")
HEADER = "Watchdog liveness: 2 new or changed flag(s)."
FOOTER = "Nothing was restarted, answered or sent to a busy owner."
REASON = re.compile(
    r"- (l1-pi-item|l1-cursor-item): no task or owner thread of its own is working "
    r"or has logged in the last [0-9]+ minutes"
)

LEDGER_STUB = '#!/bin/sh\ncase "$2" in asks) cat {asks} ;; *) cat {rows} ;; esac\n'
L7_LEDGER_STUB = (
    '#!/bin/sh\ncase "$2" in asks) case " $* " in *" --state open "*|*" --state=open "*) echo "[]" ;; '
    "*) cat {asks} ;; esac ;; *) cat {rows} ;; esac\n"
)

W1_WANT = {  # tick: (livenessFlagged, waiverRefused, items flagged, items refused)
    "w1-1": (2, 1, ["l4-nohold-item"], ["w1-waived-item"]),
    "w1-2": (0, 1, [], ["w1-waived-item"]),
    "l4-3h": (1, 1, ["l4-hold-item"], ["w1-waived-item"]),
    "l4-25h": (1, 1, ["l4-cap-item"], ["w1-waived-item"]),
}
SCAN_KEYS = ("planRepeatNew", "planRepeatFlagged", "waiverNew", "livenessFlagged", "sourceErrors",
             "notifyFailures", "readbackFailures", "churnAlerts")

L69_EXPECT = {
    "l6-idle-item": "missing-handoff", "l6-gone-item": "missing-handoff", "l6-owner-item": "missing-handoff",
    "l6-holdexp-item": "hold-expired", "l6-holdless-item": "missing-handoff",
    "ledger:l6-park-expired": "hold-expired", "ledger:l6-unparked": "missing-handoff",
    "ledger:l6-unnamed": "missing-handoff", "ledger:l6-nothread": "missing-handoff",
}
L69_HOLD = {"ledger:l6-park-named", "ledger:l6-park-expired", "ledger:l6-unparked", "ledger:l6-unnamed",
            "l6-hold-item", "l6-holdexp-item", "l6-holdless-item"}
L69_PROBES = {"l6-run", "l6-bg", "l6-blocked", "l6-request", "l9-wait", "l6-ask", "l6-gate",
              "l6-gone", "l6-error", "l6-owner-task", "l6-busy-pane", "l6-busy-conv", "l6-idle-pane"}


# ---- shared helpers

def _stamp(when):
    """A UTC time in the stub shape, e.g. 2026-12-13T17:40:00Z."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _at_ms(ms):
    return _stamp(dt.datetime.fromtimestamp(ms / 1000, UTC))


def _obl(item_id, tasks, **fields):
    """An obl item with every field the watchdog reads; unset unless given."""
    row = {"id": item_id, "tasks": tasks, "state": None, "waiting_on": None, "next_check_by": None}
    row.update(fields)
    return row


def _ledger(name, status, pane="", conversation="", **fields):
    """A ledger row with the real field shape. The state text is never read."""
    row = {"name": name, "status": status, "state": "free text, never read", "pane": pane,
           "conversation": conversation, "closed_at": None, "parked_at": None,
           "parked_why": None, "unparked_at": None}
    row.update(fields)
    return row


def _scans(rows):
    return [r for r in rows if r.get("action") == "watchdog-scan"]


def _deliveries(rows, kind):
    return [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == kind]


def _lines(path):
    return path.read_text(encoding="utf8").splitlines() if path.exists() else []


def _main_note(s, text):
    """On main the journey is expected to fail. Print what the watchdog did first: counts and status only."""
    if not s.strict:
        print(text)


def _reason_items(lines):
    """The item ids that these notice lines name with the stall reason."""
    return {m.group(1) for line in lines if (m := REASON.fullmatch(line))}


# ---- L1 and D1: two idle flags, one notice, read back

def _l1_clock(s):
    """The first L1 tick, and the shift that moves the December 13 constructed times onto its clock."""
    fixed = int(DEC13_1740.timestamp() * 1000)
    tick = fixed if s.seam else int(now_ms())
    return tick, tick - fixed


def _seed_l1(s, shift):
    """Pi and Cursor tasks have been silent since their December 13 stops. Codex is busy, but only as owner, so it does not count."""
    def at(hour, minute, second):
        return _stamp(DEC13 + dt.timedelta(hours=hour, minutes=minute, seconds=second, milliseconds=shift))

    append_rows(s.ops / "agent-check.jsonl", [
        {"utc": at(17, 3, 13), "action": "l1-constructed", "rule": "constructed", "outcome": "pass", "session": "l1-cursor-task"},
        {"utc": at(17, 7, 52), "action": "l1-constructed", "rule": "constructed", "outcome": "pass", "session": "l1-pi-task"},
        {"utc": at(17, 30, 0), "action": "l1-constructed", "rule": "constructed", "outcome": "pass", "session": "l1-codex-owner"},
    ])
    s.source("obl", {"ok": True, "read_at": at(17, 40, 0), "items": [
        {"id": "l1-pi-item", "title": "constructed item, Pi task", "owner_thread": "l1-codex-owner",
         "tasks": ["l1-pi-task"], "waiting_on": None, "next_check_by": None,
         "last_progress_utc": at(17, 7, 52), "state": None, "plane_item": None},
        {"id": "l1-cursor-item", "title": "constructed item, Cursor task", "owner_thread": "l1-codex-owner",
         "tasks": ["l1-cursor-task"], "waiting_on": None, "next_check_by": None,
         "last_progress_utc": at(17, 3, 13), "state": None, "plane_item": None},
    ]})


def l1_missed_handoff(s):
    """L1 and D1 share the two real stops and the same recorded info verdict."""
    tick, shift = _l1_clock(s)
    _seed_l1(s, shift)
    first = s.tick("l1-1", ms=tick if s.seam else None)
    _main_note(s, f"L1 shift_ms={shift} flags={first.scan.get('livenessFlagged', 0)} notices={len(first.sent('liveness'))}")
    assert "livenessSources" in first.scan, "no liveness observation"
    assert (first.scan["livenessSources"], first.scan["livenessItems"], first.scan["livenessFlagged"],
            first.scan["sourceErrors"], first.scan["sourceStatus"]) == (1, 2, 2, 0, "obl=ok ledger=missing")
    actual = [r["item"] for r in first.rows if r.get("action") == "watchdog-liveness"
              and r.get("outcome") == "missing-handoff"]
    assert sorted(actual) == sorted(L1_ITEMS), "only Pi and Cursor should be flagged"
    first.acked()
    sent, = _deliveries(first.rows, "liveness")
    assert (sent["outcome"], sent["destination"], sent["attempt"]) == ("sent", s.coord, 1)
    marker = sent["marker"]
    assert marker and isinstance(marker, str)
    saved, = [d for d in first.saved["deliveries"] if d["marker"] == marker]
    assert (saved["kind"], saved["dest"], saved["attempt"]) == ("liveness", s.coord, 1)
    assert sorted(saved["items"]) == sorted(sent["items"]) == sorted(L1_ITEMS)
    assert sum(text.startswith("Watchdog liveness:") for text in first.texts) == 1
    hits = [i for i, text in enumerate(first.texts) if f"[{marker}]" in text]
    index, = hits
    assert first.file("sends").read_text().splitlines()[index].split()[1:] == [s.coord, s.coord]
    lines = first.texts[index].split("\n")
    assert lines[0] == HEADER and lines[3:] == [FOOTER, "", f"[{marker}]"]
    assert _reason_items(lines[1:3]) == set(L1_ITEMS)

    second = s.tick("l1-2", ms=tick + 10 * MIN if s.seam else None)
    assert not _deliveries(second.rows, "liveness"), "duplicate notice"
    receipt, = [r for r in second.rows if r.get("action") == "watchdog-readback" and r.get("marker") == marker]
    assert (receipt["outcome"], receipt["kind"], receipt["destination"], receipt["attempt"]) == (
        "confirmed", "liveness", s.coord, 1)
    saved, = [d for d in second.saved["deliveries"] if d["marker"] == marker]
    assert saved["outcome"] == "confirmed" and saved["dest"] == s.coord
    s.cli_read(s.coord, 50, marker)


def l1_ledger_and_repeat(s):
    """L1-ledger and L2-L3: the idle and threadless rows are flagged once with one notice; no repeat at 17:50; one Main escalation; both flags clear."""
    base = int(now_ms())
    append_rows(s.ops / "agent-check.jsonl", [{
        "utc": _at_ms(base - 5 * MIN), "action": "l23-constructed", "rule": "constructed",
        "outcome": "pass", "session": "l23-active-owner"}])
    active = _ledger("l23-active", "active", "t3:l23-active-owner")
    active["state"] = "parked: decoy text, the status is active"
    everything = [
        _ledger("l23-idle", "active", "t3:l23-idle-owner"),
        active,
        _ledger("l23-nothread", "active"),
        _ledger("l23-done", "done", "t3:l23-done-owner", closed_at=_at_ms(base - HOUR)),
        _ledger("l23-parked", "parked", "t3:l23-parked-owner", parked_at=_at_ms(base - HOUR),
                parked_why="constructed blocker"),
    ]
    later = [row for row in everything if row["name"] != "l23-active"]
    plan = [("l23-t1", 0, everything), ("l23-t2", 10 * MIN, everything), ("l23-t3", 121 * MIN, later),
            ("l23-t4", 131 * MIN, later), ("l23-t5", 141 * MIN, [])]
    ticks = {}
    for key, offset, ledger in plan:
        s.source("ledger", ledger)
        ticks[key] = s.tick(key, ms=base + offset)
    rows = {key: tick.rows for key, tick in ticks.items()}

    def live(key, outcome, item):
        return sum(1 for r in rows[key] if r.get("action") == "watchdog-liveness"
                   and r.get("outcome") == outcome and r.get("item") == item)

    def scan(key):
        found = _scans(rows[key])
        return found[-1] if found else None

    idle, nothread = "ledger:l23-idle", "ledger:l23-nothread"
    problems = []
    first_scan, second_scan = scan("l23-t1"), scan("l23-t2")
    if first_scan is None or first_scan.get("livenessFlagged") != 2:
        problems.append(f"17:40 flagged {(first_scan or {}).get('livenessFlagged')}, want 2 (idle and threadless)")
    if live("l23-t1", "missing-handoff", idle) != 1:
        problems.append("17:40 has no missing-handoff row for the idle row")
    if live("l23-t1", "missing-handoff", nothread) != 1:
        problems.append("17:40 dropped the threadless row")
    for name in ("ledger:l23-active", "ledger:l23-done", "ledger:l23-parked"):
        if live("l23-t1", "missing-handoff", name) or live("l23-t1", "hold-expired", name):
            problems.append(f"{name} was flagged at 17:40")
    notices = len(_deliveries(rows["l23-t1"], "watchdog-alert"))
    if notices != 1:
        problems.append(f"17:40 sent {notices} watchdog notices, want 1")
    if second_scan is None or second_scan.get("livenessFlagged") != 0:
        problems.append(f"17:50 flagged {(second_scan or {}).get('livenessFlagged')} new, want 0")
    notice, = ticks["l23-t1"].sent("liveness")
    assert notice["destination"] == s.coord and sorted(notice["items"]) == [idle, nothread]
    assert sorted(ticks["l23-t1"].saved["liveness"]) == [idle, nothread]
    if ticks["l23-t2"].texts or any(_deliveries(rows["l23-t2"], kind) for kind in ("watchdog-alert", "liveness")):
        problems.append("17:50 sent a duplicate notice")
    escalations = len(_deliveries(rows["l23-t3"], "main-escalation"))
    if escalations != 1:
        problems.append(f"+2h1m made {escalations} Main escalations, want 1")
    if _deliveries(rows["l23-t4"], "main-escalation"):
        problems.append("+2h11m made a second Main escalation")
    for item in (idle, nothread):
        if live("l23-t5", "cleared", item) != 1 or item in ticks["l23-t5"].saved["liveness"]:
            problems.append(f"{item} must clear once and leave the saved flags")
    assert not problems, "; ".join(problems)


# ---- W1 and L4: waiver refusal, holds and the 24-hour cap

def _w1_obl(base):
    """Constructed items: a waiver attempt; a hold due in 2 hours; a hold due in 48 hours (capped at 24); a blocker with no named party."""
    hold = {"what": "constructed blocker", "who": "constructed party"}
    return {"ok": True, "items": [
        _obl("w1-waived-item", ["w1-idle-task"], state="waived", waiver_reason="constructed agent waiver"),
        _obl("l4-hold-item", ["l4-hold-task"], waiting_on=hold, next_check_by=_at_ms(base + 2 * HOUR)),
        _obl("l4-cap-item", ["l4-cap-task"], waiting_on=hold, next_check_by=_at_ms(base + 48 * HOUR)),
        _obl("l4-nohold-item", ["l4-nohold-task"], waiting_on={"what": "constructed blocker"},
             next_check_by=_at_ms(base + 2 * HOUR)),
    ]}


def _w1_problems(mode, rows):
    """Checks one W1 or L4 tick against W1_WANT. Returns the problems; empty means the tick passed."""
    scans = _scans(rows)
    if not scans:
        return "no watchdog-scan row"
    scan = scans[-1]
    flagged_want, refused_want, flagged_items, refused_items = W1_WANT[mode]

    def items(outcomes):
        return sorted({str(r.get("item")) for r in rows
                       if r.get("action") == "watchdog-liveness" and r.get("outcome") in outcomes})

    flagged, refused = items(("missing-handoff", "hold-expired")), items(("waiver-refused",))
    probs = []
    if scan.get("livenessFlagged") != flagged_want:
        probs.append(f"livenessFlagged={scan.get('livenessFlagged')} want {flagged_want}")
    if scan.get("waiverRefused") != refused_want:
        probs.append(f"waiverRefused={scan.get('waiverRefused')} want {refused_want}")
    if flagged != flagged_items:
        probs.append(f"flagged {flagged} want {flagged_items}")
    if refused != refused_items:
        probs.append(f"refused {refused} want {refused_items}")
    dup = _deliveries(rows, "watchdog-alert")
    if mode == "w1-2" and dup:
        fields = " ".join(f"{k}={scan.get(k)}" for k in SCAN_KEYS)
        probs.append(f"{len(dup)} watchdog-alert send(s) on the second tick, want none; scan fields {fields}")
    return "; ".join(probs)


def waiver_and_holds(s):
    """One sequence checks the repeated waiver and both deadlines."""
    base = now_ms()
    s.source("obl", _w1_obl(base))
    for key, offset in [("w1-1", 0), ("w1-2", 10 * MIN), ("l4-3h", 3 * HOUR), ("l4-25h", 25 * HOUR)]:
        problems = _w1_problems(key, s.tick(key, ms=base + offset).rows)
        assert not problems, f"{key}: {problems}"


def l5_active(s):
    """L5: a task with activity in the last 30 minutes is read and not flagged."""
    s.source("obl", {"ok": True, "items": [_obl("l5-item", ["l5-task"])]})
    recent = _stamp(dt.datetime.now(UTC) - dt.timedelta(minutes=5))
    append_rows(s.ops / "agent-check.jsonl", [{
        "utc": recent, "action": "l5-constructed", "rule": "constructed", "outcome": "pass", "session": "l5-task"}])
    t = s.tick("l5-1")
    scans = _scans(t.rows)
    assert len(scans) == 1, f"{len(scans)} scan rows in this run, want exactly one"
    read = scans[0].get("livenessItems")
    assert isinstance(read, int) and read >= 1, f"livenessItems={read}, want the constructed item read"
    flagged = [r for r in t.rows if r.get("action") == "watchdog-liveness" and r.get("item") == "l5-item"
               and r.get("outcome") in ("missing-handoff", "hold-expired")]
    assert not flagged, "the active item was flagged"


# ---- L6-L9: live controls, idle and broken items, and the park and hold controls

def _l69_check(t, items, ledger, reads, activity):
    """Problems, and the HOLD-line problems, for the L6-L9 tick. Empty lists mean it passed."""
    scans = _scans(t.rows)
    if len(scans) != 1:
        note = f"the check failed: {len(scans)} scan rows in this run, want one"
        return [note], [note]
    scan = scans[0]
    liveness = [r for r in t.rows if r.get("action") == "watchdog-liveness"]
    probs, hold = [], []
    missing = L69_PROBES - {line.split()[0] for line in reads if line.strip()}
    if missing:
        probs.append("missing thread probes: " + ", ".join(sorted(missing)))
    if not liveness or not activity:
        note = "the check failed: no liveness row or l9-wait activity to measure the wait"
        return [note], [note]
    try:
        scanned = dt.datetime.fromisoformat(liveness[0]["scanUtc"])
        age = scanned - max(dt.datetime.fromisoformat(r["utc"]) for r in activity)
    except (KeyError, TypeError, ValueError) as err:
        note = f"the check failed: {err}"
        return [note], [note]
    if age < dt.timedelta(minutes=45):
        probs.append("the long wait had recent activity")
    if len(items) != 14 or len(ledger) != 8:
        probs.append("incomplete liveness inputs")
    want = len(items) + sum(1 for r in ledger
                            if not r.get("closed_at") and str(r.get("status", "")).lower() != "done")
    if scan.get("livenessItems") != want:
        probs.append(f"livenessItems={scan.get('livenessItems')}, want {want} (the obl items and the open ledger rows)")
    if scan.get("livenessFlagged") != len(L69_EXPECT):
        probs.append(f"livenessFlagged={scan.get('livenessFlagged')}, want {len(L69_EXPECT)}")
    if "obl=ok ledger=ok" not in str(scan.get("sourceStatus")):
        probs.append(f"sourceStatus={scan.get('sourceStatus')}, want obl=ok ledger=ok")
    if scan.get("sourceErrors") != 1 or "thread-read l6-error-item" not in json.dumps(scan):
        probs.append("want one thread-read source error naming l6-error-item, "
                     f"got sourceErrors={scan.get('sourceErrors')}")
    got = {}
    for r in liveness:
        got.setdefault(str(r.get("item")), []).append(str(r.get("outcome")))
    for item in sorted(set(got) | set(L69_EXPECT)):
        have = sorted(got.get(item, []))
        wanted = [L69_EXPECT[item]] if item in L69_EXPECT else []
        if have != wanted:
            msg = f"{item} logged {', '.join(have) or 'nothing'}, want {', '.join(wanted) or 'nothing'}"
            probs.append(msg)
            if item in L69_HOLD:
                hold.append(msg)
    return probs, hold


def l6_l9_controls(s):
    """L6-L9: live controls are not flagged; idle, gone, owner-busy and expired items each get their one flag; the park and hold controls go on the HOLD line."""
    now = dt.datetime.now(UTC)

    def ago(hours):
        return _stamp(now - dt.timedelta(hours=hours))

    def ahead(hours):
        return _stamp(now + dt.timedelta(hours=hours))

    named = {"what": "constructed wait", "who": "constructed owner"}
    write_json(s.ops / "canned-threads.json", {
        "l6-run": {"thread": {"activeRunId": "constructed-run"}},
        "l6-bg": {"thread": {"pendingBackgroundTasks": ["constructed-task"]}},
        "l6-blocked": {"thread": {"blockedOnThreadWait": True}},
        "l6-request": {"thread": {"pendingRequestCount": 1}},
        "l9-wait": {"thread": {"blockedOnThreadWait": True}},
        "l6-ask": {"thread": {}},
        "l6-gate": {"thread": {}},
        "l6-idle": {"thread": {}},
        "l6-gone": {"gone": True},
        "l6-error": {"error": True},
        "l6-hold": {"thread": {}},
        "l6-holdexp": {"thread": {}},
        "l6-holdless": {"thread": {}},
        "l6-owner-task": {"thread": {}},
        "l6-busy-pane": {"thread": {"activeRunId": "constructed-run"}},
        "l6-idle-pane": {"thread": {}},
        "l6-busy-conv": {"thread": {"pendingBackgroundTasks": ["constructed-task"]}},
        "l6-park-owner": {"thread": {}},
        "l6-unparked-owner": {"thread": {}},
        "l6-unnamed-owner": {"thread": {}},
    })
    append_rows(s.ops / "agent-check.jsonl", [
        {"session": "l9-wait", "utc": ago(0.75), "action": "wait-start", "outcome": "pass"}])
    write_json(s.ops / "open-items.json", {"items": {"gate-l6": {
        "kind": "gate", "runId": "l6-gate-run", "ownerThread": "l6-gate", "firstSeen": ago(0.5)}}})
    items = [
        _obl("l6-run-item", ["l6-run"]), _obl("l6-bg-item", ["l6-bg"]),
        _obl("l6-blocked-item", ["l6-blocked"]), _obl("l6-request-item", ["l6-request"]),
        _obl("l6-ask-item", ["l6-ask"]), _obl("l9-wait-item", ["l9-wait"]),
        _obl("l6-gate-item", ["l6-gate"]), _obl("l6-idle-item", ["l6-idle"]),
        _obl("l6-gone-item", ["l6-gone"]), _obl("l6-error-item", ["l6-error"]),
        _obl("l6-owner-item", ["l6-owner-task"], owner_thread="l6-busy-pane"),
        _obl("l6-hold-item", ["l6-hold"], waiting_on=named, next_check_by=ahead(2)),
        _obl("l6-holdexp-item", ["l6-holdexp"], waiting_on=named, next_check_by=ago(1)),
        _obl("l6-holdless-item", ["l6-holdless"], waiting_on={"what": "constructed wait"},
             next_check_by=ahead(2)),
    ]
    ledger = [
        _ledger("l6-park-named", "parked", "t3:l6-park-owner", parked_at=ago(2), parked_why="constructed blocker"),
        _ledger("l6-park-expired", "parked", "t3:l6-park-owner", parked_at=ago(25), parked_why="constructed blocker"),
        _ledger("l6-unparked", "active", "t3:l6-unparked-owner", parked_at=ago(2),
                parked_why="constructed blocker", unparked_at=ago(1)),
        _ledger("l6-unnamed", "parked", "t3:l6-unnamed-owner", parked_at=ago(2), parked_why=""),
        _ledger("l6-busy-pane", "active", "t3:l6-busy-pane"),
        _ledger("l6-busy-conv", "active", "t3:l6-idle-pane", "t3:l6-busy-conv"),
        _ledger("l6-nothread", "active"),
        _ledger("l6-done", "done", "t3:l6-park-owner", closed_at=ago(1)),
    ]
    asks = [{"worker": "l6-ask", "state": "open"}]
    s.source("obl", {"ok": True, "items": items})
    write_json(s.work / "l6-ledger.json", ledger)
    write_json(s.work / "l6-asks.json", asks)
    s.stub("ledger", LEDGER_STUB.format(asks=shlex.quote(str(s.work / "l6-asks.json")),
                                        rows=shlex.quote(str(s.work / "l6-ledger.json"))))
    t = s.tick("l69-1")
    activity = [r for r in read_rows(s.ops / "agent-check.jsonl") if r.get("session") == "l9-wait"]
    probs, hold = _l69_check(t, items, ledger, _lines(s.work / "l69-1.reads"), activity)
    parts = probs + (["park and hold controls: " + "; ".join(hold)] if hold else [])
    assert not parts, "; ".join(parts)


# ---- L7: a cleared dependency, a followed one, a refused waiver and an unknown dependency

def _l7_problems(t, item_count):
    scans = _scans(t.rows)
    if len(scans) != 1:
        return f"{len(scans)} scan rows in this run, want one"
    scan = scans[0]
    liveness = [r for r in t.rows if r.get("action") == "watchdog-liveness"]

    def got(item):
        return sorted(str(r.get("outcome")) for r in liveness if r.get("item") == item)

    probs = []
    if len(liveness) != 2 or scan.get("livenessFlagged") != 2 or scan.get("waiverRefused") != 1:
        probs.append("expected one cleared dependency and one refused waiver")
    if scan.get("livenessItems") != item_count:
        probs.append(f"livenessItems={scan.get('livenessItems')}, want {item_count} (the obl items; the ledger has no open row)")
    if "obl=ok ledger=ok" not in str(scan.get("sourceStatus")):
        probs.append(f"sourceStatus={scan.get('sourceStatus')}, want obl=ok ledger=ok")
    if scan.get("sourceErrors") != 1:
        probs.append(f"sourceErrors={scan.get('sourceErrors')}, want 1 (the unknown dependency only)")
    if "dependency-read l7-unknown-item" not in json.dumps(scan):
        probs.append("the scan row does not name the unknown dependency")
    if got("l7-cleared-item") != ["cleared-dependency"]:
        probs.append(f"l7-cleared-item logged {got('l7-cleared-item')}, want cleared-dependency")
    if got("l7-followed-item"):
        probs.append(f"l7-followed-item logged {got('l7-followed-item')}, want nothing (followed and live)")
    if got("l7-waived-item") != ["waiver-refused"]:
        probs.append(f"l7-waived-item logged {got('l7-waived-item')}, want waiver-refused")
    if got("l7-unknown-item"):
        probs.append(f"l7-unknown-item logged {got('l7-unknown-item')}, want nothing (a named source error only)")
    return "; ".join(probs)


def l7_dependency(s):
    """L7: a cleared dependency is logged once, a followed one is quiet, a waiver is refused, and an unknown dependency is a named source error only."""
    now = dt.datetime.now(UTC)
    write_json(s.ops / "canned-threads.json", {
        "l7-cleared-task": {"thread": {}}, "l7-followed-task": {"thread": {}}, "l7-waived-task": {"thread": {}}})
    append_rows(s.ops / "agent-check.jsonl", [{
        "utc": _stamp(now - dt.timedelta(minutes=1)), "action": "l7-constructed", "rule": "constructed",
        "outcome": "pass", "session": "l7-followed-task"}])
    closed = _stamp(now - dt.timedelta(hours=2))
    later = _stamp(now + dt.timedelta(hours=2))
    before = _stamp(now - dt.timedelta(hours=3))

    def waiting(ref):
        return {"what": "constructed wait", "who": "l7-owner", "ref": ref}

    items = [
        _obl("l7-cleared-item", ["l7-cleared-task"], waiting_on=waiting("ask:7"), next_check_by=later,
             last_progress_utc=before),
        _obl("l7-followed-item", ["l7-followed-task"], waiting_on=waiting("ask:7"), next_check_by=later,
             last_progress_utc=before),
        _obl("l7-unknown-item", ["l7-unknown-task"], waiting_on=waiting("ask:99"), next_check_by=later,
             last_progress_utc=before),
        _obl("l7-waived-item", ["l7-waived-task"], state="waived", waiver_reason="constructed waiver",
             waiting_on=waiting("ask:7"), next_check_by=later, last_progress_utc=before),
    ]
    s.source("obl", {"ok": True, "items": items})
    write_json(s.work / "l7-asks.json", [{"id": 7, "state": "relayed", "closed_at": closed, "answered_at": closed}])
    write_json(s.work / "l7-workstreams.json", [])
    s.stub("ledger", L7_LEDGER_STUB.format(asks=shlex.quote(str(s.work / "l7-asks.json")),
                                           rows=shlex.quote(str(s.work / "l7-workstreams.json"))))
    problems = _l7_problems(s.tick("l7-1"), len(items))
    assert not problems, problems


GROUPS = {
    "liveness-l1": (("L1", "D1"), l1_missed_handoff),
    "liveness-l1-ledger-l2-l3": (("L1-ledger", "L2-L3"), l1_ledger_and_repeat),
    "liveness-waiver-holds": (("W1", "L4"), waiver_and_holds),
    "liveness-l5-active": (("L5",), l5_active),
    "liveness-l6-l9-controls": (("L6-L9", "R4-R5"), l6_l9_controls),
    "liveness-l7-dependency": (("L7",), l7_dependency),
}
