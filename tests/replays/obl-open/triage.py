"""Replay three recorded decisions and one long card from an unreadable gate file."""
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


def recorded(s, index):
    failures, scan, verdict = windows()[index]
    tick = millis(scan)
    shift = 0 if s.seam else now_ms() - tick
    append_rows(s.log, (dict(row, utc=iso(millis(row) + shift)) for row in failures))
    write_json(s.triage_file, dict(severity=verdict["triageSeverity"], recommended_action=verdict["triageAction"],
                                   summary="constructed summary for recorded verdict"))
    t = s.tick("recorded", tick + shift)
    data = read_json(s.triage_input)
    assert set(data) == TRIAGE_FIELDS, "triage fields changed"
    assert data["workflowFailures"] == t.scan["workflowFailures"] == len(failures)
    for row in failures:
        assert f'{row["workflow"]} {row["stage"]} {row["outcome"]}' in data["details"], "missing recorded failure"
    end, = [r for r in t.rows if r.get("action") == "scheduled-run" and r.get("workflow") == "watchdog-hourly"]
    assert all(end[k] == verdict[k] for k in ("triageSeverity", "triageAction")), "wrong verdict"
    print("D1", index, "shift_ms", shift, "historical", scan["workflowFailures"],
          "fresh", t.scan["workflowFailures"], "result", end["outcome"])
    assert t.scan["candidateCount"] == len(failures) and end["outcome"] == verdict["outcome"]
    assert not t.sent("watchdog-alert")


def long_card(s):
    write_json(s.ops / "open-items.json", {"items": "bad"})
    summary = "constructed B1 detail." * 50000
    write_json(s.triage_file, dict(severity="info", summary=summary, recommended_action="ack"))
    ids = handoffs.seed(s)
    t = s.tick("source", now_ms() + 70 * 60_000)
    assert t.scan["sourceErrors"] == 1 and t.scan["outcome"] == "candidates"
    assert sum(d.startswith("source-error open-gates:") for d in t.result["details"].splitlines()) == 1, "missing open-gates error"
    assert "source-error open-gates:" in t.scan["detail"]
    t.acked()
    card, = t.sent("watchdog-alert")
    handoffs.check(s, t, ids)
    assert card["noticeCut"] == 1
    body, = [text for text in t.texts if f'[{card["marker"]}]' in text]
    assert len(body) <= 8000
    match = re.search(r"full text at (.+?)\]", body)
    assert match, "no full detail path"
    path = Path(match[1]).resolve()
    assert path.is_relative_to(s.work) and summary in path.read_text(), "1.1 MB summary lost"


GROUPS = {f"window-{i}": (("D1",), partial(recorded, index=i)) for i in range(3)}
GROUPS["long-card"] = (("B1-send",), long_card)
