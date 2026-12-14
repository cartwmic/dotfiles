#!/usr/bin/env python3
"""Construct quiet handoffs and one paused run on the existing long-card scan."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys


def db_path():
    home = Path(os.environ["HOME"]).resolve()
    db = (home / ".t3/userdata/statev2.sqlite").resolve(strict=True)
    assert home == Path(os.environ["TMPDIR"]).resolve() / "home" and db.is_relative_to(home)
    assert home.parent.name == "obl-exit" and home.parent.parent.name == "homes"
    return db


def seed(s):
    # Only the pull request metadata is constructed. T3 created the threads and messages.
    ids = (s.ops / "handoffs").read_text().splitlines()
    assert len(set(ids)) == len(ids) == 20
    with sqlite3.connect(db_path().as_uri() + "?mode=rw", uri=True) as conn:
        for i, tid in enumerate(ids):
            prs = [dict(repository=f"example/constructed-handoff-project-{i}", number=n,
                        snapshot={"state": "open"}) for n in range(1, 16)]
            updated = conn.execute("""UPDATE orchestration_v2_projection_threads
                SET payload_json=json_set(payload_json, '$.pullRequests', json(?))
                WHERE thread_id=?""", (json.dumps(prs), tid))
            assert updated.rowcount == 1, "missing scratch handoff"
    s.switch("QUIET", 1)
    return ids


def install(s, env):
    # If there is no sqlite3 executable, use Python's SQLite engine on the same
    # database and the actual watchdog queries. Only the read-only CLI form is accepted.
    helper = s.stubs / "handoffs"
    s.stub(helper.name, Path(__file__).read_text())
    env.update(WATCHDOG_QUIET_BIN=helper, WATCHDOG_SQLITE_BIN=shutil.which("sqlite3") or helper,
               WATCHDOG_T3_QUESTIONS_FILE=s.work / "questions.json")


def check(s, t, ids):
    assert t.scan["quietToJudge"] == 20, t.scan.get("quiet", "no quiet evidence")
    judged, = [r for r in t.rows if r.get("action") == "watchdog-quiet" and r["outcome"] == "judged"]
    assert judged["notice"] == "sent"
    assert {r["threadId"] for r in judged["threads"] if r.get("verdict") == "handoff"} == set(ids)
    assert any(r.get("action") == "open-told" and r.get("runId") == "scratch-paused"
               and r.get("delivered") and r.get("to") == [s.coord] for r in t.rows)
    markers = []
    for kind in ("quiet", "open-items", "watchdog-alert"):
        row, = t.sent(kind)
        marker = row["marker"]
        assert marker and marker not in markers and row["destination"] == s.coord
        markers.append(marker)
        body, = [text for text in t.texts if f"[{marker}]" in text]
        assert len(body) <= 8000
        saved, = [d for d in t.saved["deliveries"] if d["marker"] == marker]
        assert saved["dest"] == s.coord and saved["sentAt"] > 0 and saved["outcome"] == "pending"
        if kind == "open-items":
            assert "scratch-paused" in body
        else:
            path = Path(saved["fullPath"]).resolve(strict=True)
            assert path.is_relative_to(s.work) and str(path) in body and row["noticeCut"] == 1
            full = path.read_text()
            assert full == saved["body"] and len(full) > 8000
            if kind == "quiet":
                assert all(tid in full for tid in ids) and full.count("example/constructed-handoff-project-") == 300
    s.cli_read(s.coord, 50, *markers)


if __name__ == "__main__":
    if sys.argv[1:] == ["quiet"]:
        items = json.load(sys.stdin)["threads"]
        verdicts = [dict(threadId=r["threadId"], messageId=r["messageId"], step=r["step"], verdict="handoff")
                    for r in items if len(r["openPrs"]) == 15]
        print(json.dumps(dict(verdicts=verdicts, errors=[])))
    else:
        db = db_path()
        assert sys.argv[1:] == ["-readonly", "-json", str(db)]
        assert sys.stdin.readline().strip() == ".timeout 3000"
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3) as conn:
            conn.row_factory = sqlite3.Row
            print(json.dumps([dict(r) for r in conn.execute(sys.stdin.read())]))
