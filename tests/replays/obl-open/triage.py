"""Replay three recorded decisions and the constructed unreadable sources."""
from datetime import datetime
from functools import partial
from pathlib import Path
import re

import handoffs

from scratch import FIXTURES, append_rows, iso, now_ms, read_json, read_rows, write_json

TRIAGE_FIELDS = set("""agentCheckErrors workflowFailures crashedRuns traceErrors planeSyncFailures
    planeSyncStale linksExpiring missedWakes incompleteApprovals stalledThreads threadCheckFailures
    orphanSubagents stewardFaults churnAlerts details""".split())


def windows():
    groups, failures, scan = [], [], None
    for row in read_rows(FIXTURES / "d1-recorded-scans.jsonl"):
        if row["kind"] == "failure-in-window" and scan is None:
            failures.append(row)
        elif row.get("action") == "watchdog-scan" and failures and scan is None:
            scan = row
        else:
            assert scan and row["action"] == "scheduled-run" and row["outcome"] == "info-logged"
            groups.append((failures, scan, row))
            failures, scan = [], None
    assert len(groups) == 3 and not failures and scan is None, "incomplete recorded windows"
    return groups


def millis(row):
    return round(datetime.fromisoformat(row["utc"].replace("Z", "+00:00")).timestamp() * 1000)


def recorded(s, index, idle):
    failures, scan, verdict = windows()[index]
    tick = millis(scan)
    shift = 0 if s.seam else now_ms() - tick
    append_rows(s.log, (dict(row, utc=iso(millis(row) + shift)) for row in failures))
    write_json(s.triage_file, dict(severity=verdict["triageSeverity"], recommended_action=verdict["triageAction"],
                                   summary="constructed summary for recorded verdict"))
    if index == 0:
        s.switch("PLAN_REPEAT", 0)
    s.source("obl", {"ok": True, "items": [{"id": "d1-idle", "tasks": []}] if idle else []})
    t = s.tick("recorded", tick + shift)
    data = read_json(s.triage_input)
    assert set(data) == TRIAGE_FIELDS, "triage fields changed"
    assert data["workflowFailures"] == t.scan["workflowFailures"] == len(failures)
    for row in failures:
        assert f'{row["workflow"]} {row["stage"]} {row["outcome"]}' in data["details"], "missing recorded failure"
    end, = [r for r in t.rows if r.get("action") == "scheduled-run" and r.get("workflow") == "watchdog-hourly"]
    assert all(end[k] == verdict[k] for k in ("triageSeverity", "triageAction")), "wrong verdict"
    print("D1", index, "idle", idle, "shift_ms", shift, "historical", scan["workflowFailures"],
          "fresh", t.scan["workflowFailures"], "flags", t.scan.get("livenessFlagged", 0), "result", end["outcome"])
    assert t.scan.get("livenessFlagged", 0) == idle and t.scan["candidateCount"] == len(failures) + idle
    assert end["outcome"] == ("alerted:ack" if idle else verdict["outcome"])
    assert len(t.sent("watchdog-alert")) == idle
    if not idle:
        assert not any(t.scan.get(k) for k in ("planRepeatFlagged", "waiverRefused", "livenessFlagged"))


def source_error(s, source, fault):
    large = source == "obl" and fault == "exit"
    gate = source == "ledger" and fault == "shape"
    if gate:
        s.switch("PLAN_REPEAT", 0)
        write_json(s.ops / "open-items.json", {"items": "bad"})
    if fault == "shape":
        s.source(source, {"ok": False, "items": []})
    else:
        s.stub(source, "#!/bin/sh\n" + ("exit 1\n" if fault == "exit" else "echo invalid\n"))
    if large:
        summary = "constructed B1 detail." * 50000
        write_json(s.triage_file, dict(severity="info", summary=summary, recommended_action="ack"))
        ids = handoffs.seed(s)
    t = s.tick("source", now_ms() + 70 * 60_000 if large else None)
    assert t.scan["sourceErrors"] == 1 + gate and t.scan["outcome"] == "candidates"
    assert f"{source}=error" in t.scan["sourceStatus"]
    details = t.result["details"].splitlines()
    for name in ([source, "open-gates"] if gate else [source]):
        assert sum(d.startswith(f"source-error {name}:") for d in details) == 1, f"missing {name} error"
        assert f"source-error {name}:" in t.scan["detail"]
    t.acked()
    card, = t.sent("watchdog-alert")
    if large:
        handoffs.check(s, t, ids)
        assert card["noticeCut"] == 1
        body, = [text for text in t.texts if f'[{card["marker"]}]' in text]
        assert len(body) <= 8000
        match = re.search(r"full text at (.+?)\]", body)
        assert match, "no full detail path"
        path = Path(match[1]).resolve()
        assert path.is_relative_to(s.work) and summary in path.read_text(), "1.1 MB summary lost"


GROUPS = {}
for i in range(3):
    for flag in (False, True):
        names = ("D1",) if flag else ("D1", "D1-routine")
        GROUPS[f"window-{i}-{int(flag)}"] = (names, partial(recorded, index=i, idle=flag))
for src in ("ledger", "obl"):
    for mode in ("json", "shape", "exit"):
        names = ("L8-ledger",) if src == "ledger" else ("L8", "B1-send") if mode == "exit" else ("L8",)
        GROUPS[f"{src}-{mode}"] = (names, partial(source_error, source=src, fault=mode))
