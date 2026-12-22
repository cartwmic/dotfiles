#!/usr/bin/env python3
"""decision-measures: the numbers that say whether the decision inbox (dot_t3/workflows/decision.ts, AGENT-146) works. Read-only.

    python3 scripts/decision-measures.py [--log workflows.jsonl] [--db statev2.sqlite] [--main-thread ID] [--first 20] [--since 2026-12-22]

M1  wait per decision: stage `decision` rows `answered` (waitMs, per key).
M2  share of answers that are `other` (a listed `other`, not a bad choice): the most in any 20 answers in a row (all of them when fewer than 20). Above 8: the cards are the wrong shape.
M3  answers by `answeredBy` (the TITLE of the signalling thread, stamped by T3: the page user's name versus the chat thread's title; the first real card must show that the two doors read differently, DESIGN.md section 8). 0 page answers of the first 20: drop the page from the instructions.
M6  bad answers that got past T3: `answered` rows with choiceValid:false or reasonMissing:true. 0 is expected by design: T3 refuses a choice that is not on the card and a choice that needs a reason with none
    at signal time (exit 1, nothing reaches the workflow; proved on T3 0.1.16), so the workflow's own checks only see an answer that got past that.
    What was probed: a bad choice, a missing required reason, a non-JSON value. That T3 refuses a bare string, null or array answer is an ASSUMPTION, not probed. A quiet M6 is therefore not a sign that P-26 is followed
    (a refused signal leaves no row); there is no change-course number for it, and any non-zero count means T3's check changed: look at that row.
M7  cards merely dismissed: they ended with no answer, and neither a newer card (`card-superseded`) nor `decision-close` (`card-closed`) ended them.
    A card an agent withdrew by hand (`t3 workflow withdraw`) counts too, so the share can only read too high. Above 1 in 5 of the ended cards: change course.
M8  lost answers, confirmed: T3 refused the answer (`reply-undelivered`) and T3's own record does not show it in the waiting thread since, or it did not reach the gate its card stood for (`card-answer-forward-failed`).
    One is enough to change course. An answer passed on to a different thread than the one that refused it still counts.
    m8_check: answers that may have arrived (`reply-unconfirmed`, or a forward with uncertain:true) and that T3's record does not show. Someone looks at each one; they never change course by themselves.
M9  cards whose message in Main T3 did not confirm: `opened` rows with mainNotified:false. coordinatorTold says whether the warning reached the Coordinator.
M4  Coordinator messages in Main per day: text starts `Coordinator:` or `Coordinator,` (exact case) and not `Coordinator: URGENT:`.
M5  urgent messages per day: text starts `URGENT:` or `Coordinator: URGENT:` (exact case; Michael's own lowercase chat is not counted). Above 3 a day: tighten the urgent rule. M4 and M5 never count a message twice.
M4 and M5 come from T3's own database (the CLI has no timestamps). If T3 changes that table, this prints "schema changed" and exits 1.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import statistics
import sys
from pathlib import Path

REPLY_FAILED = ("reply-undelivered", "reply-unconfirmed")
MAIN_THREAD = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"


def utc_time(text: str) -> str:
    """A date or time as the log writes it (UTC). A time without a zone is UTC."""
    try:
        at = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date or time: {text!r} (use 2026-12-22 or 2026-12-22T10:00Z)")
    return (at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def default_log() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "agent-ops" / "workflows.jsonl"


def default_db() -> Path:
    return Path.home() / ".t3/userdata/statev2.sqlite"


def decision_rows(log: Path, since: str = "", settled: set[str] | None = None) -> list[dict]:
    """The rows of real cards from `since` on. The run ids of cards that a newer card or decision-close ended are added to `settled`."""
    rows: list[dict] = []
    if not log.is_file():
        return rows
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or str(row.get("utc") or "") < since:
            continue
        if settled is not None and row.get("outcome") in ("card-superseded", "card-closed"):
            settled.add(str(row.get("card")))
        if not (row.get("workflow") == "decision" and (row.get("stage") == "decision" or row.get("outcome") == "card-answer-forward-failed")):
            continue
        if str(row.get("key") or "").startswith("proof-"):  # the live proof card (decision-open proof-cli-...), not a real decision
            continue
        rows.append(row)
    return rows


def change_course(rows: list[dict], settled: set[str], arrived: set[str] = frozenset()) -> dict:
    """M7 to M9. A card counts once it has ended: an open card is neither answered nor dismissed. `arrived` holds the run ids whose answer is in the waiting thread after all."""
    unanswered = [r for r in rows if r.get("outcome") == "timeout"]
    dismissed = [str(r.get("key")) for r in unanswered if str(r.get("run")) not in settled]
    ended = len(unanswered) + sum(1 for r in rows if r.get("outcome") == "answered")
    lost, check = [], []
    for r in rows:
        if r.get("outcome") == "card-answer-forward-failed" or (r.get("outcome") in REPLY_FAILED and str(r.get("run")) not in arrived):
            uncertain = r.get("outcome") == "reply-unconfirmed" or r.get("uncertain") is True
            (check if uncertain else lost).append({"key": r.get("key"), "detail": r.get("detail"), "told": r.get("told")})
    return {
        "m7_dismissed": dismissed,
        "m7_dismissed_share": round(len(dismissed) / ended, 3) if ended else None,
        "m8_lost_answers": lost,
        "m8_check": check,
        "m9_not_shown_in_main": [str(r.get("key")) for r in rows if r.get("outcome") == "opened" and r.get("mainNotified") is False],
        "change_course": bool(lost) or len(dismissed) * 5 > ended,
    }


def answer_measures(rows: list[dict], first: int) -> dict:
    answered = [r for r in rows if r.get("outcome") == "answered"]
    window = answered[:first]
    waits = [r["waitMs"] for r in answered if isinstance(r.get("waitMs"), (int, float))]
    by: dict[str, int] = {}
    for r in window:
        by[str(r.get("answeredBy") or "(none)")] = by.get(str(r.get("answeredBy") or "(none)"), 0) + 1
    is_other = [1 if (r.get("choice") == "other" and r.get("choiceValid") is not False) else 0 for r in answered]
    size = max(1, first)
    other = max((sum(is_other[i : i + size]) for i in range(max(1, len(is_other) - size + 1))), default=0)
    bad = sum(1 for r in window if r.get("choiceValid") is False or r.get("reasonMissing") is True)
    return {
        "opened": sum(1 for r in rows if r.get("outcome") == "opened"),
        "answered": len(answered),
        "timeouts": sum(1 for r in rows if r.get("outcome") == "timeout"),
        "m1_wait_ms_median": int(statistics.median(waits)) if waits else None,
        "m1_wait_ms_per_key": {str(r.get("key")): r.get("waitMs") for r in answered},
        "m2_other_of_window": other,
        "m3_answered_by": by,
        "m6_bad_signals_of_window": bad,
        "m6_note": "0 expected: T3 refuses a bad choice, a missing required reason and a non-JSON value at signal time (probed on T3 0.1.16); it is an assumption, not probed, that a bare string, null or array answer is refused too; this only counts a bad answer that got past T3",
        "window": len(window),
    }


def t3_rows(db: Path, queries: list[tuple[str, tuple]]) -> list[list[tuple]]:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error as err:
        raise SystemExit(f"cannot open {db}: {err}")
    try:
        return [con.execute(sql, args).fetchall() for sql, args in queries]
    except sqlite3.Error as err:
        print(f"schema changed: {err}", file=sys.stderr)
        raise SystemExit(1)
    finally:
        con.close()


def arrived_answers(db: Path, rows: list[dict]) -> set[str]:
    """The run ids of failed replies whose answer is in the waiting thread after all: a late arrival, or passed on by hand. The answer text starts `Decision <key>: `."""
    failed = [r for r in rows if r.get("outcome") in REPLY_FAILED and r.get("thread")]
    sql = (
        "select 1 from orchestration_v2_projection_messages where role='user' and thread_id in (?, ?) "
        "and substr(coalesce(json_extract(payload_json,'$.text'),''), 1, length(?)) = ? limit 1"
    )
    queries = []
    for r in failed:
        bare, start = str(r["thread"]).removeprefix("mcp:"), f"Decision {r.get('key')}: "
        queries.append((sql, (bare, f"mcp:{bare}", start, start)))
    return {str(r.get("run")) for r, found in zip(failed, t3_rows(db, queries)) if found}


def day_counts(db: Path, thread: str) -> list[dict]:
    sql = (
        "with t as (select substr(created_at,1,10) d, coalesce(json_extract(payload_json,'$.text'),'') x "
        "from orchestration_v2_projection_messages where thread_id=? and role='user') "
        "select d, sum((x glob 'Coordinator:*' or x glob 'Coordinator,*') and not (x glob 'Coordinator: URGENT:*')) m4, "
        "sum(x glob 'URGENT:*' or x glob 'Coordinator: URGENT:*') m5 from t group by d order by d desc limit 14"
    )
    found, = t3_rows(db, [(sql, (thread,))])
    return [{"day": d, "m4": int(a or 0), "m5": int(b or 0)} for d, a, b in found]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", type=Path, default=default_log())
    ap.add_argument("--db", type=Path, default=default_db())
    ap.add_argument("--main-thread", default=MAIN_THREAD)
    ap.add_argument("--first", type=int, default=20)
    ap.add_argument("--since", type=utc_time, help="only log rows from this UTC time on, as an ISO date or time")
    args = ap.parse_args(argv)
    settled: set[str] = set()
    rows = decision_rows(args.log, args.since or "", settled)
    has_db = args.db.is_file()
    arrived = arrived_answers(args.db, rows) if has_db else set()
    out = {**answer_measures(rows, args.first), **change_course(rows, settled, arrived)}
    out["m4_m5_per_day"] = day_counts(args.db, args.main_thread) if has_db else "no T3 database at " + str(args.db)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
