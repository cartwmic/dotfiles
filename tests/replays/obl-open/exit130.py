"""Watchdog confirms a direct send that exits 130. Three cases run at once, each in its own scratch home.

Cases: delivered before the 130 exit, not delivered, and delivered to a different scratch thread. Each case runs
two ticks: the card tick, then a later scan beyond the read-back deadline. Only scratch servers, scratch threads and
the stub clients are used. Run from the repository root as: python3 -I -B tests/replays/obl-open/exit130.py
"""
import os
import sys
from pathlib import Path

# fd 1 carries the PASS line only. Keep a saved copy of it, then send fd 1 to stderr before any helper can print.
REAL_STDOUT = os.dup(1)
os.dup2(2, 1)
sys.stdout = sys.stderr
HERE = Path(__file__).resolve().parent
os.chdir(HERE.parents[2])  # the git commands in replay.py run from the repository root
sys.path.insert(0, str(HERE))

import hashlib  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
from concurrent.futures import ProcessPoolExecutor  # noqa: E402

import replay  # noqa: E402
from receipts import Home, absent_from, deliveries, hit, lines_of, num, rws, st_at  # noqa: E402
from scratch import Scratch  # noqa: E402

# Case name -> the shim fault. The card tick is 194 minutes, the later scan 225: 31 minutes past the read-back deadline.
CASES = {"delivered": "exit130-after", "not-delivered": "exit130-before", "wrong-destination": "exit130-wrong"}
CARD_TICK, LATER_TICK = 194, 225
ZERO_SCAN = ("notifyFailures", "cardNoticeFailures", "readbackFailures", "cardReadbackFailures")
PASS_LINE = b"PASS exit130 delivered=1 not-delivered=1 wrong-destination=1 cleaned=3\n"


class Miss(Exception):
    """A failed check. Its message is a check name only, never content."""


def need(ok, check):
    if not ok:
        raise Miss(check)


def thread_messages(s, thread):
    out = subprocess.run([s.binary, "thread", "show", "--messages", "800", "--json", thread, "--base-dir", s.base],
                         capture_output=True, text=True, timeout=120, check=True)
    return json.loads(out.stdout)["messages"]


def card_record(t):
    cards = [d for d in deliveries(t) if d.get("kind") == "watchdog-alert"]
    need(len(cards) == 1, "card-record")
    return cards[0]


def card_row(t):
    rows = rws(t, "watchdog-delivery", kind="watchdog-alert")
    need(len(rows) == 1, "card-row")
    return rows[0]


def card_title(t):
    need(t.file("question.json").exists(), "card-question")
    # The title sits under "request", as open-items reads it. name and runId stay at the top level.
    request = json.loads(t.file("question.json").read_text()).get("request") or {}
    return str(request.get("title") or "")


def card_lines(t, marker):
    """The shim's send-log lines (body file, asked-for id, mapped id) whose body carries the card marker."""
    return [line for line in lines_of(t.file("sends")) if len(line) == 3 and marker in Path(line[0]).read_text()]


def zero_scan(t):
    return all(num(t.scan, key) == 0 for key in ZERO_SCAN)


def read_marker(s, thread, marker):
    """The real thread holds the marker once, and its text matches the send log (thread_read.py)."""
    try:
        s.cli_read(thread, 800, marker)
    except AssertionError as err:
        raise Miss("marker-location") from err


def journey(case, s, ev):
    h = Home(s, ledger=["bf-card"])
    started = time.monotonic()
    t1 = h.tick(f"{case}-t1", CARD_TICK, f"{CASES[case]} {s.coord}")
    ev["tick1_s"] = round(time.monotonic() - started, 1)
    started = time.monotonic()
    t2 = h.tick(f"{case}-t2", LATER_TICK)
    ev["tick2_s"] = round(time.monotonic() - started, 1)

    card = card_record(t1)
    marker = card.get("marker")
    need(isinstance(marker, str) and marker.startswith("wd-watchdog-alert-"), "card-marker")
    row = card_row(t1)
    need(row.get("marker") == marker and row.get("route") == "direct" and row.get("attempt") == 1, "row-identity")
    need(row.get("exitCode") == 130 and "threadIdUsed" not in row and "retriedFrom" not in row, "row-exit")
    need(bool(row.get("stderr130")), "row-stderr")
    need(card.get("exitCode") == 130 and card.get("dest") == s.coord and card.get("anchor") == "anchor", "card-record")
    cl = card_lines(t1, marker)
    sends = len(cl)
    title = card_title(t1)
    prefixed = title.startswith("NOT NOTIFIED: ")
    need("Watchdog" in title, "card-title")
    ev.update(marker=marker, exit=row.get("exitCode"), route=row.get("route"), destination="coordinator", card_sends=sends,
              notify_failures=row.get("notifyFailures"), card_notice_failures=row.get("cardNoticeFailures"),
              readback=card.get("readback"), outcome=card.get("outcome"), title_prefixed=prefixed,
              stderr130=bool(row.get("stderr130")),
              flag_set=("ledger:bf-card" in (t1.saved.get("liveness") or {})) and ("ledger:bf-card" in (t2.saved.get("liveness") or {})))
    need(ev["flag_set"], "flag-cleared")

    if case == "delivered":
        need(card["outcome"] == "confirmed" and card["readback"] == "confirmed", "card-outcome")
        need(row["readback"] == "confirmed" and row["notifyFailures"] == 0 and row["cardNoticeFailures"] == 0, "row-counts")
        need(not prefixed, "card-title-prefix")
        need(sends == 1 and cl[0][1] == s.coord and cl[0][2] == s.coord, "send-count")
        need(hit(t1, "exit130-after", s.coord), "fault-logged")
        # The real CLI read: the seed, the liveness notice and the card, in that order, with the card once.
        msgs = thread_messages(s, s.coord)
        texts = [str(m.get("text", "")) for m in msgs]
        liveness = [d for d in deliveries(t1) if d.get("kind") == "liveness"]
        need(len(liveness) == 1, "liveness-record")
        live = liveness[0]["marker"]
        cards_at = [i for i, text in enumerate(texts) if marker in text]
        live_at = [i for i, text in enumerate(texts) if live in text]
        need(len(cards_at) == 1 and len(live_at) == 1 and live_at[0] < cards_at[0], "order")
        anchor_msg = msgs[live_at[0]]
        need(card["anchorRunId"] == str(anchor_msg.get("runId") or "")
             and card["anchorSha"] == hashlib.sha256(texts[live_at[0]].encode()).hexdigest(), "anchor")
        read_marker(s, s.coord, marker)
        need(absent_from(s, s.main_real, marker), "main-absent")
        ev["marker_found"] = "coordinator"
    elif case == "not-delivered":
        need(card["outcome"] == "not-sent" and card["readback"] == "pending", "card-outcome")
        need(row["readback"] == "pending" and row["notifyFailures"] == 1 and row["cardNoticeFailures"] == 1, "row-counts")
        need(prefixed, "card-title-prefix")
        need(sends == 0, "send-count")
        need(hit(t1, "exit130-before", s.coord), "fault-logged")
        need(absent_from(s, s.coord, marker) and absent_from(s, s.main_real, marker), "absent")
        ev["marker_found"] = "none"
    else:
        need(card["outcome"] == "not-sent" and card["readback"] == "pending", "card-outcome")
        need(row["readback"] == "pending" and row["notifyFailures"] == 1 and row["cardNoticeFailures"] == 1, "row-counts")
        need(prefixed, "card-title-prefix")
        need(sends == 1 and cl[0][1] == s.coord and cl[0][2] == s.main_real, "send-count")
        need(hit(t1, "exit130-wrong", s.coord), "fault-logged")
        need(absent_from(s, s.coord, marker), "coordinator-absent")
        read_marker(s, s.main_real, marker)
        ev["marker_found"] = "main"

    # Later scan: no read-back, no resend, no new card send (no delivery row, no fresh card marker), and every count is zero.
    # The record keeps its state.
    readback_rows = len(rws(t1, "watchdog-readback", kind="watchdog-alert")) + len(rws(t2, "watchdog-readback", kind="watchdog-alert"))
    resends = sum(marker in text for text in t2.texts)
    card_rows = len(rws(t2, "watchdog-delivery", kind="watchdog-alert"))
    fresh_texts = sum("wd-watchdog-alert-" in text for text in t2.texts)
    need(readback_rows == 0, "readback-row")
    need(resends == 0 and card_lines(t2, marker) == [], "resend")
    need(card_rows == 0, "later-card-row")
    need(fresh_texts == 0, "later-card-text")
    need(zero_scan(t2), "later-scan-counts")
    need(st_at(t2, marker) == card["outcome"], "later-state")
    ev.update(later_readback_rows=readback_rows, later_resends=resends, later_card_rows=card_rows,
              later_fresh_card_texts=fresh_texts, later_scan_zero=True)


def run_case(case, root, port, main):
    started = time.monotonic()
    work = root / "homes" / case
    ev = {"case": case}
    problem = None
    try:
        s = Scratch(root, work, port, main, True)
        with s.server():
            journey(case, s, ev)
    except Miss as err:
        problem = str(err)
    except Exception as err:  # the type only: the message can carry paths or content
        problem = "error-" + type(err).__name__
    finally:
        os.chdir(root)
        shutil.rmtree(work, ignore_errors=True)
        ev["cleaned"] = not work.exists()
    if problem is None and not ev["cleaned"]:
        problem = "cleanup"
    ev["seconds"] = round(time.monotonic() - started, 1)
    ev["problem"] = problem or "none"
    print("EVIDENCE", case, json.dumps(ev, sort_keys=True), file=sys.stderr, flush=True)
    return case, problem


def main():
    started = time.monotonic()
    root = Path(tempfile.mkdtemp(prefix="exit130.", dir="/tmp"))
    results = []
    failed = []
    try:
        (root / "homes").mkdir()
        sha = replay.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        replay.runtime(root, sha)
        main_id, _source, has_main = replay.stage(root, sha)
        need(has_main and bool(main_id), "setup-main")
        ports = replay.ports(len(CASES))
        with ProcessPoolExecutor(max_workers=len(CASES)) as pool:
            futures = [pool.submit(run_case, case, root, port, main_id) for case, port in zip(CASES, ports)]
            results = [future.result() for future in futures]
    except Miss as err:
        failed.append(("setup", str(err)))
    except Exception as err:
        failed.append(("setup", "error-" + type(err).__name__))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    failed += [(case, problem) for case, problem in results if problem]
    if root.exists():
        failed.append(("staging", "cleanup"))
    if failed or len(results) != len(CASES):
        for case, problem in failed:
            print(f"FAIL exit130 {case} {problem}", file=sys.stderr)
        return 1
    print("Elapsed seconds", round(time.monotonic() - started, 1), file=sys.stderr, flush=True)
    os.write(REAL_STDOUT, PASS_LINE)
    return 0


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Assertions are required")
    sys.exit(main())
