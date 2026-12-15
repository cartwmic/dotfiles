"""Recorded failures, empty recipients, progress and confirmation of the first card."""

import datetime as dt
import subprocess
from collections import Counter
from pathlib import Path

from scratch import FIXTURES, append_rows, iso, now_ms, read_rows

MINUTE = 60_000
NAMES = ("R1-R2", "B1-card", "B1-empty", "R3", "ledger-obl-missing", "B1-receipts")
R1_KEY = "r1-1"
R1_ITEMS = {f"item-{n:02d}" for n in range(1, 13)}
FAILED_READBACKS = ("readback-failed", "receipt-unconfirmed")

# Constructed R3 rows: run, item, minute, stage, outcome. Minutes are offsets from ten minutes back.
R3_EVENTS = [
    ("r3a-A", "item-r3a", 0, "prepare-worktree", "checked"),
    ("r3a-A", "item-r3a", 1, "end", "plan-failed"),
    ("r3a-B", "item-r3a", 2, "prepare-worktree", "checked"),
    ("r3a-B", "item-r3a", 3, "end", "plan-failed"),
    ("r3a-A", "item-r3a", 4, "prepare-worktree", "created"),
    ("r3b-A", "item-r3b", 0, "prepare-worktree", "checked"),
    ("r3b-A", "item-r3b", 1, "end", "plan-failed"),
    ("r3b-B", "item-r3b", 2, "prepare-worktree", "checked"),
    ("r3b-B", "item-r3b", 3, "end", "plan-failed"),
    ("r3b-C", "item-r3b", 4, "prepare-worktree", "checked"),
    ("r3b-C", "item-r3b", 5, "prepare-worktree", "created"),
    ("r3b-D", "item-r3b", 6, "prepare-worktree", "checked"),
    ("r3b-D", "item-r3b", 7, "end", "plan-failed"),
]


def is_text(value):
    return isinstance(value, str) and value != ""


def ms_of(utc):
    return round(dt.datetime.fromisoformat(utc.replace("Z", "+00:00")).timestamp() * 1000)


def lines_of(path):
    """Whitespace-split lines of a shim log. A missing file reads as no lines."""
    if not path.is_file():
        return []
    return [line.split() for line in path.read_text(encoding="utf8").splitlines() if line.strip()]


def sends_of(s, key):
    """Each send the shim captured on one tick: its fields and its exact text."""
    out = []
    for p in lines_of(s.work / f"{key}.sends"):
        copy = Path(p[0])
        text = copy.read_text(encoding="utf8", errors="replace") if len(p) >= 3 and copy.is_file() else ""
        out.append((p, text))
    return out


def deliveries(saved):
    """The saved delivery records. A missing or odd file reads as none, so the checks that need them fail."""
    rows = saved.get("deliveries") if isinstance(saved, dict) else None
    return [d for d in rows if isinstance(d, dict)] if isinstance(rows, list) else []


def in_window(d, t0, t1):
    ms = d.get("sentAt")
    return isinstance(ms, (int, float)) and t0 <= ms <= t1


def cli_problem(s, thread, markers, label):
    """Read a thread through the scratch CLI against its captured sends. Returns the reason, or ''."""
    try:
        s.cli_read(thread, 50, *markers)
    except (AssertionError, subprocess.SubprocessError) as err:
        return f"{label}: {err}"
    return ""


def seed_r1(s):
    """Append the recorded plan-failed stops, rebased so the newest is one minute old.

    The fixture's plan-gate-pass rows are not stops, so they are filtered out here.
    """
    stops = [r for r in read_rows(FIXTURES / "r1-plan-failures.jsonl") if r.get("kind") != "plan-gate-pass"]
    assert stops, "R1-R2: the fixture has no stop rows"
    stamps = [ms_of(r["utc"]) for r in stops]
    shift = now_ms() - MINUTE - max(stamps)
    append_rows(s.log, [
        {k: v for k, v in r.items() if k not in ("label", "kind")} | {"utc": iso(ms + shift)}
        for r, ms in zip(stops, stamps)
    ])
    return shift


def seed_r3(s):
    base = now_ms() - 10 * MINUTE
    append_rows(s.log, [
        {"workflow": "change", "run": run, "item": item, "stage": stage, "outcome": outcome, "utc": iso(base + minute * MINUTE)}
        for run, item, minute, stage, outcome in R3_EVENTS
    ])


# ---- R1-R2 and B1-card, from the R1 tick

def r1_problems(s, r1, w0, w1):
    probs = []
    scan = r1.scan
    flags = (r1.result.get("planRepeatFlagged"), scan.get("planRepeatFlagged"), scan.get("planRepeatNew"))
    if flags != (12, 12, 12):
        probs.append(f"planRepeatFlagged (result, row) and planRepeatNew are {flags}, want (12, 12, 12)")

    esc = r1.sent("main-escalation")
    if len(esc) != 1:
        probs.append(f"{len(esc)} main escalation(s) sent in the R1 scan, want 1")
    else:
        e = esc[0]
        if not isinstance(e.get("items"), list) or len(e["items"]) != 12:
            probs.append("the main escalation does not name 12 items")
        if e.get("anchor") != "empty":
            probs.append("the main escalation anchor is not empty")
        if e.get("destination") != s.main:
            probs.append("the main escalation destination is not the Main constant")

    rep = r1.sent("plan-repeat")
    if len(rep) != 1:
        probs.append(f"{len(rep)} plan-repeat notice(s) sent, want 1")
    else:
        p = rep[0]
        if not isinstance(p.get("items"), list) or set(p["items"]) != R1_ITEMS or len(p["items"]) != 12:
            probs.append("the repeat notice does not name exactly item-01 to item-12")
        if p.get("destination") != s.coord:
            probs.append("the plan-repeat notice did not go to the Coordinator")
        if p.get("anchor") != "empty":
            probs.append("the plan-repeat notice anchor is not empty")

    cards = r1.sent("watchdog-alert")
    if len(cards) != 1:
        probs.append(f"{len(cards)} watchdog-alert card(s) sent in the R1 tick, want 1")
    else:
        c = cards[0]
        if r1.rows.index(c) <= r1.rows.index(scan):
            probs.append("the R1 card was sent before the scan")
        if c.get("anchor") != "anchor":
            probs.append("the R1 card anchor is not anchor")
        if c.get("destination") != s.coord:
            probs.append("the R1 card did not go to the Coordinator")

    # Every R1 send: one saved record with the same marker, destination, anchor and attempt, inside the R1 window,
    # and one captured text that holds the marker and went to the same destination (public and scratch ids).
    saved = deliveries(r1.saved)
    caps = sends_of(s, R1_KEY)
    for r in (x for x in r1.rows if x.get("action") == "watchdog-delivery" and x.get("outcome") == "sent"):
        m = r.get("marker")
        if not is_text(m):
            probs.append("an R1 send has no marker")
            continue
        recs = [d for d in saved if d.get("marker") == m]
        if len(recs) != 1:
            probs.append(f"an R1 send has {len(recs)} saved records, want 1")
            continue
        d = recs[0]
        if (d.get("kind"), d.get("dest"), d.get("anchor"), d.get("attempt")) != (r.get("kind"), r.get("destination"), r.get("anchor"), r.get("attempt")) or r.get("attempt") != 1:
            probs.append("an R1 send does not match its saved record (kind, destination, anchor or attempt)")
        if not in_window(d, w0, w1):
            probs.append("an R1 send is saved outside the R1 window")
        if not isinstance(d.get("sentAt"), (int, float)) or r.get("time") != iso(d["sentAt"]):
            probs.append("an R1 send's row time does not match its saved send time")
        dest_real = s.main_real if r.get("destination") == s.main else r.get("destination")
        hits = [p for p, text in caps if f"[{m}]" in text]
        if len(hits) != 1:
            probs.append(f"an R1 send has {len(hits)} captured texts with its marker, want 1")
        elif (hits[0][1], hits[0][2]) != (r.get("destination"), dest_real):
            probs.append("an R1 send was captured for another destination")

    if not any(len(p) >= 3 and p[1] == s.main and p[2] == s.main_real for p in lines_of(s.work / f"{R1_KEY}.sends")):
        probs.append("no shim send line maps the Main constant to scratch Main")
    if not any(len(p) >= 2 and p[0] == s.main and p[1] == s.main_real for p in lines_of(s.work / f"{R1_KEY}.reads")):
        probs.append("no shim read line maps the Main constant to scratch Main")
    return probs


def card_problems(r1):
    c = Counter(r.get("outcome") for r in r1.rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert")
    if c["sent"] >= 1 and c["not-sent"] == 0:
        return []
    return [f"card notice outcomes sent={c['sent']} not-sent={c['not-sent']}; want at least one sent and no failed send"]


# ---- B1-empty: the pending records, the CLI reads, and the be-confirm tick

def empty_capture(s, r1, w0, w1):
    """The R1 pending records: plan-repeat and Main escalation (empty anchors), and the card (anchor)."""
    saved = deliveries(r1.saved)
    probs, rec = [], {}
    for kind, dest in (("plan-repeat", s.coord), ("main-escalation", s.main)):
        hits = [d for d in saved if d.get("kind") == kind and d.get("dest") == dest and in_window(d, w0, w1)]
        if len(hits) != 1:
            probs.append(f"{kind} records sent in the R1 window: {len(hits)}, want 1")
            continue
        d = hits[0]
        if d.get("anchor") != "empty":
            probs.append(f"{kind} anchor is not empty")
        if d.get("attempt") != 1:
            probs.append(f"{kind} attempt is not 1")
        if d.get("outcome") != "pending":
            probs.append(f"{kind} record is not pending")
        if not is_text(d.get("marker")):
            probs.append(f"{kind} record has no marker")
        rec[kind] = d
    cards = [d for d in saved if d.get("kind") == "watchdog-alert" and d.get("dest") == s.coord and in_window(d, w0, w1)]
    if len(cards) != 1:
        probs.append(f"watchdog-alert records sent in the R1 window: {len(cards)}, want 1")
    elif cards[0].get("anchor") != "anchor" or cards[0].get("attempt") != 1 or not is_text(cards[0].get("marker")):
        probs.append("the card record is not anchored on its first attempt with a marker")
    else:
        rec["watchdog-alert"] = cards[0]
    return probs, rec


def be_confirm_problems(s, t2, expect, w0, w1):
    """The be-confirm tick: no send, both markers read back once in their destination, saved records confirmed."""
    probs = []
    if sum(1 for r in t2.rows if r.get("action") == "watchdog-scan") != 1:
        probs.append("the be-confirm tick does not have one scan row")
    if any(r.get("action") == "watchdog-delivery" for r in t2.rows):
        probs.append("the be-confirm tick sent a notice, want none on unchanged input")
    saved = deliveries(t2.saved)
    dest_of = {"plan-repeat": s.coord, "main-escalation": s.main}
    for kind, marker in expect:
        conf = [r for r in t2.rows if r.get("action") == "watchdog-readback" and r.get("outcome") == "confirmed" and r.get("marker") == marker and r.get("kind") == kind]
        if len(conf) != 1:
            probs.append(f"{kind} confirmed {len(conf)} times in the be-confirm tick, want 1")
            continue
        if (conf[0].get("destination"), conf[0].get("anchor"), conf[0].get("attempt")) != (dest_of[kind], "empty", 1):
            probs.append(f"{kind} read back with the wrong destination, anchor or attempt")
        if any(r.get("action") == "watchdog-readback" and r.get("marker") == marker and r.get("outcome") in FAILED_READBACKS for r in t2.rows):
            probs.append(f"{kind} has a failed read-back in the be-confirm tick")
        recs = [d for d in saved if d.get("marker") == marker]
        if len(recs) != 1 or recs[0].get("outcome") != "confirmed":
            probs.append(f"{kind} saved record is not confirmed")
            continue
        d = recs[0]
        if not (in_window(d, w0, w1) and (d.get("kind"), d.get("dest"), d.get("anchor"), d.get("attempt")) == (kind, dest_of[kind], "empty", 1)):
            probs.append(f"{kind} saved record does not match its send")
    return probs


# ---- R3 and ledger-obl-missing, from the R3 tick

def r3_problems(t3):
    probs = []
    if t3.scan.get("planRepeatFlagged") != 13:
        probs.append(f"scan flagged {t3.scan.get('planRepeatFlagged')} repeat items, want 13 (12 from R1 plus item-r3a only)")
    pr = t3.sent("plan-repeat")
    if not pr:
        probs.append("no plan-repeat notice sent in the R3 scan")
    elif pr[-1].get("anchor") != "anchor":
        probs.append(f"the R3 Coordinator notice anchor is {pr[-1].get('anchor')}, want anchor")
    return probs


def ledger_problems(scan):
    want = {"livenessSources": 0, "livenessItems": 0, "sourceErrors": 0, "sourceStatus": "obl=missing ledger=missing"}
    got = {k: scan.get(k) for k in want}
    return [] if got == want else [f"the scan read the sources as {got}; want {want}"]


# ---- B1-receipts: the R1 card's read-back across clean captures

def receipt_problems(coord, captures, saved):
    """captures: (name, rows) for the clean ticks, R1 first. The R1 card must be confirmed once, with its saved record."""
    def is_card(r):
        return r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"

    probs = []
    for name, rows in captures:
        if any(is_card(r) and not all(is_text(r.get(k)) for k in ("marker", "destination", "time")) for r in rows):
            probs.append(f"a card send in {name} is not saved with marker, destination and time")
    cards = [r for r in captures[0][1] if is_card(r)]
    if not cards:
        return probs + ["no card sent in the R1 tick"]
    for c in cards:
        m = c.get("marker")
        if not is_text(m):
            probs.append("the R1 card has no marker")
            continue
        conf = [r for _, rows in captures for r in rows if r.get("action") == "watchdog-readback" and r.get("kind") == "watchdog-alert" and r.get("marker") == m and r.get("outcome") == "confirmed"]
        if len(conf) != 1:
            probs.append(f"the R1 card confirmed {len(conf)} times in the clean captures, want 1")
            continue
        if (conf[0].get("anchor"), conf[0].get("destination"), conf[0].get("attempt")) != ("anchor", coord, 1):
            probs.append("the R1 card confirm does not match its send (anchor, destination or attempt)")
        if any(r.get("action") == "watchdog-readback" and r.get("marker") == m and r.get("outcome") in FAILED_READBACKS for _, rows in captures for r in rows):
            probs.append("the R1 card has a failed read-back in a clean capture")
        recs = [d for d in saved if d.get("marker") == m]
        if len(recs) != 1 or recs[0].get("outcome") != "confirmed":
            probs.append("the saved record of the R1 card is not confirmed")
        elif (recs[0].get("kind"), recs[0].get("dest"), recs[0].get("anchor"), recs[0].get("attempt")) != ("watchdog-alert", coord, "anchor", 1):
            probs.append("the saved record of the R1 card does not match its send (kind, destination, anchor or attempt)")
    return probs


def run_chain(s, probs):
    for label, thread in (("Coordinator", s.coord), ("Main", s.main_real)):
        p = cli_problem(s, thread, (), f"{label} thread before R1 is not empty")
        if p:
            probs["R1-R2"].append(p)

    r1_start = now_ms()
    shift = seed_r1(s)
    r1 = s.tick(R1_KEY)
    r1_end = now_ms()
    if not s.strict:
        print(
            f"main observation R1-R2: shift_ms={shift} planRepeatFlagged={r1.scan.get('planRepeatFlagged')}, "
            f"plan-repeat notices={len(r1.sent('plan-repeat'))}, main escalations={len(r1.sent('main-escalation'))}, "
            f"card sends={len(r1.sent('watchdog-alert'))}"
        )
        if "planRepeatFlagged" not in r1.scan:
            probs["R1-R2"].append("no feature on main")
            return
    probs["R1-R2"] += r1_problems(s, r1, r1_start, r1_end)
    probs["B1-card"] += card_problems(r1)

    cap, rec = empty_capture(s, r1, r1_start, r1_end)
    probs["B1-empty"] += cap
    expect = []
    if not cap:
        m_plan, m_main, m_card = rec["plan-repeat"]["marker"], rec["main-escalation"]["marker"], rec["watchdog-alert"]["marker"]
        expect = [("plan-repeat", m_plan), ("main-escalation", m_main)]
        for p in (
            cli_problem(s, s.coord, (m_plan, m_card), "B1-empty: Coordinator thread read"),
            cli_problem(s, s.main_real, (m_main,), "B1-empty: Main thread read"),
        ):
            if p:
                probs["B1-empty"].append(p)
    be = s.tick("be-confirm")
    if expect:
        probs["B1-empty"] += be_confirm_problems(s, be, expect, r1_start, r1_end)

    seed_r3(s)
    r3 = s.tick("r3-1")
    probs["R3"] += r3_problems(r3)
    probs["ledger-obl-missing"] += ledger_problems(r3.scan)
    probs["B1-receipts"] += receipt_problems(s.coord, [("R1", r1.rows), ("be-confirm", be.rows), ("r3-1", r3.rows)], deliveries(r3.saved))



def chain(s):
    probs = {name: [] for name in NAMES}
    run_chain(s, probs)
    failed = [f"{name}: {'; '.join(reasons)}" for name, reasons in probs.items() if reasons]
    assert not failed, " | ".join(failed)


GROUPS = {
    "historical-chain": (NAMES, chain),
}
