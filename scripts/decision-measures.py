#!/usr/bin/env python3
"""decision-measures: the numbers that say whether the decision inbox (dot_t3/workflows/decision.ts, AGENT-146) works. It only reads, and appends each result to its own log.

    python3 scripts/decision-measures.py [--log workflows.jsonl] [--db statev2.sqlite] [--main-thread ID] [--first 20] [--since 2026-12-22]

M1  wait per decision: stage `decision` rows `answered` (waitMs, per key).
M2  share of answers that are `other` (a listed `other`, not a bad choice): the most in any 20 answers in a row (all of them when fewer than 20). Above 8: the cards are the wrong shape.
M3  answers by `answeredBy` (the TITLE of the signalling thread, stamped by T3: the page user's name versus the chat thread's title; the first real card must show that the two doors read differently, DESIGN.md section 8). 0 page answers of the first 20: drop the page from the instructions.
M6  bad answers that got past T3: `answered` rows with choiceValid:false or reasonMissing:true. 0 is expected by design: T3 refuses a choice that is not on the card and a choice that needs a reason with none
    at signal time (exit 1, nothing reaches the workflow; proved on T3 0.1.16), so the workflow's own checks only see an answer that got past that.
    What was probed: a bad choice, a missing required reason, a non-JSON value. That T3 refuses a bare string, null or array answer is an ASSUMPTION, not probed. A quiet M6 is therefore not a sign that the main-inbox skill is followed
    (a refused signal leaves no row); there is no change-course number for it, and any non-zero count means T3's check changed: look at that row.
M7  cards the owner merely dismissed: `answered` rows with the choice `dismissed`. A card that expired or that an agent withdrew is not one. Above 1 in 5 of the answered cards: change course.
M8  lost answers: a failed reply (`reply-undelivered`, `reply-unconfirmed`) or a failed forward to a gate (`card-answer-forward-failed`) more than an hour old, whose thread is in T3's record without the answer. One is enough to change course.
    A `reply-undelivered` whose warning also failed for the Coordinator and for Main (`told` names nobody who may have it) is lost after an hour even with no thread to look in.
    An answer that arrived late or that someone passed on is in the record, so it is not lost. A failed row of a run with no `answered` row was a notice, not an answer, and is not counted.
    m8_check: a failure nobody can judge from here: under an hour old, or somebody was told and there is no thread to look in, the thread is on another machine, or there is no T3 database. Look at each one; they do not change course.
M9  cards whose message T3 did not confirm in the Coordinator's thread: `opened` rows with postedIn `main` (it went there instead) or `nowhere`.
M4  Coordinator messages in Main per day: text starts `Coordinator:` or `Coordinator,` (exact case) and not `Coordinator: URGENT:`.
M5  urgent messages per day: text starts `URGENT:` or `Coordinator: URGENT:` (exact case; the owner's own lowercase chat is not counted). Above 3 a day: tighten the urgent rule. M4 and M5 never count a message twice.
M4 and M5 come from T3's own database (the CLI has no timestamps). If T3 changes that table, this prints "schema changed" and exits 1.
A restart in the middle of a step writes that step's row again, so `opened`, `answered`, `withdrawn` and `timeout` count once per run, and a failure once per run and thread (its last row).
Every run appends one JSON line to $XDG_STATE_HOME/decision-measures/log.jsonl (default ~/.local/state): the UTC time, `action_id`, `first` (answer window), `outcome` (ok, change-course, failed, or usage-error), since, counts on success (answered, M7, M8), `operation`, `path` (when a file failed), and `error` on failure, and duration_ms.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import statistics
import sys
import time
from pathlib import Path

FORWARD_FAILED = "card-answer-forward-failed"
ANSWER_FAILED = ("reply-undelivered", "reply-unconfirmed", FORWARD_FAILED)


def configured_thread():
    root = Path(os.environ.get("CHEZMOI_SOURCE_DIR", Path(__file__).resolve().parents[1]))
    for path in (root / "dot_t3/workflows/decision.ts", Path.home() / ".t3/workflows/decision.ts"):
        try:
            for line in path.read_text().splitlines():
                if line.startswith("const MAIN_THREAD_ID = ") and line.count('"') >= 2:
                    return line.split('"')[1]
        except (OSError, UnicodeError):
            continue
    return ""


class _RunError(RuntimeError):
    def __init__(self, operation: str, message: str, path: str | None = None) -> None:
        super().__init__(message)
        self.operation = operation
        self.message = message
        self.path = path


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.last_error = ""

    def _print_message(self, message: str, file=None) -> None:
        if message and file is sys.stdout:
            file.write(message)
            file.flush()
            return
        super()._print_message(message, file)

    def error(self, message: str) -> None:
        self.last_error = message
        super().error(message)


def utc_time(text: str) -> str:
    """A date or time as the log writes it (UTC). A time without a zone is UTC."""
    try:
        at = datetime.datetime.fromisoformat(text)
        utc = (at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"not a date or time: {text!r} (use 2026-12-22 or 2026-12-22T10:00Z)")
    return utc.strftime("%Y-%m-%dT%H:%M:%S")


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def default_log() -> Path:
    return state_dir() / "agent-ops" / "workflows.jsonl"


def log_run(row: dict) -> None:
    """A log that cannot be written is said on stderr and never changes the answer."""
    path = state_dir() / "decision-measures" / "log.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError as err:
        print(f"decision-measures: could not write {path}: {err}", file=sys.stderr)


def default_db() -> Path:
    return Path.home() / ".t3/userdata/statev2.sqlite"


def decision_rows(log: Path, since: str = "") -> list[dict]:
    """The rows of real cards from `since` on."""
    rows: list[dict] = []
    if not log.is_file():
        return rows
    try:
        text = log.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise _RunError("read_log", f"cannot read {log}: {err}", str(log))
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or str(row.get("utc") or "") < since:
            continue
        if not (row.get("workflow") == "decision" and (row.get("stage") == "decision" or row.get("outcome") == FORWARD_FAILED)):
            continue
        if str(row.get("key") or "").startswith("proof-"):  # the live proof card (decision-open proof-cli-...), not a real decision
            continue
        rows.append(row)
    return rows


def once_per_run(rows: list[dict], outcome: str) -> list[dict]:
    return list({r.get("run") or f"row {i}": r for i, r in enumerate(rows) if r.get("outcome") == outcome}.values())


def reached_nobody(row: dict) -> bool:
    told = row.get("told")
    return row.get("outcome") == "reply-undelivered" and isinstance(told, list) and all(t.get("state") == "absent" for t in told)


def change_course(rows: list[dict], found: dict[int, bool], hour_ago: str) -> dict:
    """M7 to M9. `found` says for the place in `rows` of a failure whether its answer is in its thread; a failure that cannot be looked up is not in it."""
    answered = once_per_run(rows, "answered")
    answered_runs = {r.get("run") for r in answered}
    dismissed = [str(r.get("key")) for r in answered if r.get("choice") == "dismissed"]
    failures = {(r.get("run"), r["outcome"] == FORWARD_FAILED): (i, r) for i, r in enumerate(rows) if r.get("outcome") in ANSWER_FAILED and r.get("run") in answered_runs}
    lost, check = [], []
    for i, r in failures.values():
        if found.get(i):
            continue
        judged = (i in found or reached_nobody(r)) and str(r.get("utc") or "") <= hour_ago
        (lost if judged else check).append({"key": r.get("key"), "detail": r.get("detail"), "told": r.get("told")})
    return {
        "m7_dismissed": dismissed,
        "m7_dismissed_share": round(len(dismissed) / len(answered), 3) if answered else None,
        "m8_lost_answers": lost,
        "m8_check": check,
        "m9_coordinator_not_told": [str(r.get("key")) for r in once_per_run(rows, "opened") if r.get("postedIn") in ("main", "nowhere")],
        "change_course": bool(lost) or len(dismissed) * 5 > len(answered),
    }


def answer_measures(rows: list[dict], first: int) -> dict:
    answered = once_per_run(rows, "answered")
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
        "opened": len(once_per_run(rows, "opened")),
        "answered": len(answered),
        "withdrawn": len(once_per_run(rows, "withdrawn")),
        "timeouts": len(once_per_run(rows, "timeout")),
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
        raise _RunError("open_db", f"cannot open {db}: {err}", str(db))
    try:
        return [con.execute(sql, args).fetchall() for sql, args in queries]
    except sqlite3.Error as err:
        raise _RunError("query_db", f"schema changed: {err}", str(db))
    finally:
        con.close()


def look_for_answers(db: Path, rows: list[dict]) -> dict[int, bool]:
    """For the place in `rows` of each failure whose thread is in T3's record: does a message to that thread hold the answer? It may stand inside another message: a warning that was passed on, or a gate's forward."""
    failed = [(i, r, str(r.get("thread") or "").removeprefix("mcp:")) for i, r in enumerate(rows) if r.get("outcome") in ANSWER_FAILED]
    sql = (
        "select exists (select 1 from orchestration_v2_projection_messages where thread_id in (?1, ?2)), "
        "exists (select 1 from orchestration_v2_projection_messages where role='user' and thread_id in (?1, ?2) and instr(json_extract(payload_json,'$.text'), ?3))"
    )
    queries = [(sql, (bare, f"mcp:{bare}", f"Card {r.get('run')} answers gate " if r["outcome"] == FORWARD_FAILED else f"Decision {r.get('key')}: ")) for _, r, bare in failed]
    return {i: bool(got[0][1]) for (i, _, _), got in zip(failed, t3_rows(db, queries)) if got[0][0]}


def day_counts(db: Path, thread: str) -> list[dict]:
    sql = (
        "with t as (select substr(created_at,1,10) d, coalesce(json_extract(payload_json,'$.text'),'') x "
        "from orchestration_v2_projection_messages where thread_id=? and role='user') "
        "select d, sum((x glob 'Coordinator:*' or x glob 'Coordinator,*') and not (x glob 'Coordinator: URGENT:*')) m4, "
        "sum(x glob 'URGENT:*' or x glob 'Coordinator: URGENT:*') m5 from t group by d order by d desc limit 14"
    )
    found, = t3_rows(db, [(sql, (thread,))])
    return [{"day": d, "m4": int(a or 0), "m5": int(b or 0)} for d, a, b in found]


def measure(args: argparse.Namespace, now: datetime.datetime) -> dict:
    rows = decision_rows(args.log, args.since or "")
    has_db = args.db.is_file()
    found = look_for_answers(args.db, rows) if has_db else {}
    hour_ago = (now - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    out = {**answer_measures(rows, args.first), **change_course(rows, found, hour_ago)}
    if has_db and not args.main_thread:
        raise _RunError("read_workflow", "supply --main-thread when the decision workflow is unavailable")
    out["m4_m5_per_day"] = day_counts(args.db, args.main_thread) if has_db else "no T3 database at " + str(args.db)
    return out


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    now = datetime.datetime.now(datetime.timezone.utc)
    action_id = f"{time.time_ns()}-{os.getpid()}"
    parser_kw: dict[str, object] = {
        "prog": "decision-measures",
        "description": __doc__,
        "formatter_class": lambda prog: argparse.RawDescriptionHelpFormatter(prog, width=80),
    }
    if sys.version_info >= (3, 14):
        parser_kw["color"] = False
    ap = _Parser(**parser_kw)
    ap.add_argument("--log", type=Path, default=default_log())
    ap.add_argument("--db", type=Path, default=default_db())
    ap.add_argument("--main-thread", default=configured_thread())
    ap.add_argument("--first", type=int, default=20)
    ap.add_argument(
        "--since",
        type=utc_time,
        help="only log rows from this UTC time on (YYYY-MM-DD or YYYYMMDD, optional T/t/space + time, optional Z or +-HH[:MM])",
    )

    def log(outcome: str, since: str | None, first: int | None, **extra: object) -> None:
        row: dict[str, object] = {
            "utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "action_id": action_id,
            "action": "measure",
            "outcome": outcome,
            "since": since,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
        if first is not None:
            row["first"] = first
        for k, v in extra.items():
            if v is not None:
                row[k] = v
        log_run(row)

    def _silence_broken_stdout() -> None:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except OSError:
            pass

    try:
        args = ap.parse_args(argv)
    except OSError as err:
        msg = f"decision-measures: failed to write help to stdout: {err}"
        print(msg, file=sys.stderr)
        log("failed", None, None, operation="write_stdout", error=msg)
        _silence_broken_stdout()
        return 1
    except SystemExit as exc:
        if exc.code == 0:
            try:
                sys.stdout.flush()
            except OSError as err:
                msg = f"decision-measures: failed to write help to stdout: {err}"
                print(msg, file=sys.stderr)
                log("failed", None, None, operation="write_stdout", error=msg)
                _silence_broken_stdout()
                return 1
            raise
        log("usage-error", None, None, operation="parse_args", error=ap.last_error or "usage error")
        raise

    try:
        out = measure(args, now)
    except _RunError as err:
        print(err.message, file=sys.stderr)
        log("failed", args.since, args.first, operation=err.operation, path=err.path, error=err.message)
        return 1
    try:
        print(json.dumps(out, indent=2, sort_keys=True))
        sys.stdout.flush()
    except OSError as err:
        msg = f"decision-measures: failed to write report to stdout: {err}"
        print(msg, file=sys.stderr)
        log("failed", args.since, args.first, operation="write_stdout", error=msg)
        _silence_broken_stdout()
        return 1
    log(
        "change-course" if out["change_course"] else "ok",
        args.since,
        args.first,
        answered=out["answered"],
        **{name: len(out[name]) for name in ("m7_dismissed", "m8_lost_answers", "m8_check")},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
